"""`puxti capture` — propagate a structural change as a reviewable PR."""

from typing import NoReturn, Optional

import typer
from rich.markup import escape
from rich.panel import Panel
from rich.text import Text

from puxti.cli._app import app
from puxti.cli._shared import (
    _confirm,
    _load_workspace,
    _print_diffs,
    _run,
    console,
    err_console,
)
from puxti.connectors.dbt import ColumnRenameCollisionError, DbtConnector
from puxti.connectors.github import GitHubConnector
from puxti.connectors.registry import build_configured_connectors
from puxti.core.capture import SemanticCapture, _build_user_message
from puxti.core.graph import KnowledgeGraph
from puxti.core.ingestion import CONNECTOR as INGESTION_CONNECTOR
from puxti.core.ingestion import ingestion_readers, ingestion_table_id, is_ingestion_id
from puxti.llm import COST_UNKNOWN_HINT
from puxti.models import ChangeEvent, ChangeType, PropagationResult, UnverifiedReason
from puxti.propagation.engine import PropagationEngine
from puxti.settings import settings


@app.command()
def capture(
    entity: str = typer.Option(
        ...,
        "--entity",
        "-e",
        help="Entity ID being changed (e.g. model.jaffle_shop.orders.order_date)",
    ),
    before: str = typer.Option(..., help="Value before the change (e.g. old column name)"),
    after: str = typer.Option(..., help="Value after the change (e.g. new column name)"),
    description: str = typer.Option(
        ...,
        "--description",
        "-d",
        help="Human description of what this change means and why",
    ),
    repo: Optional[str] = typer.Option(
        None,
        help=(
            "GitHub repository to open PR against (owner/repo) — required unless "
            "--dry-run. Falls back to .puxti.yml connectors.dbt.repo."
        ),
    ),
    base_branch: Optional[str] = typer.Option(
        None, help="Base branch for the PR (default: main or from .puxti.yml)."
    ),
    dbt_project_dir: Optional[str] = typer.Option(
        None,
        "--dbt-project-dir",
        help="Path to dbt project root (overrides .puxti.yml and DBT_PROJECT_DIR)",
    ),
    repo_subdir: Optional[str] = typer.Option(
        None,
        "--repo-subdir",
        help="Subdirectory of the repo where the dbt project lives (e.g. 'sports_sims'). "
        "Use when the dbt project is not at the repo root.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Show the cost estimate, then run the capture and print the diffs without "
            "saving to the Knowledge Graph or calling GitHub. Calls the LLM."
        ),
    ),
) -> None:
    """Propagate a schema change safely across the stack as a reviewable PR.

    Captures the semantic meaning of a column rename or other structural change,
    reasons about downstream impact, and previews the generated diffs before
    asking for confirmation to open GitHub PRs.

    Use --dry-run to see the cost estimate and the exact diffs before anything is
    written. It makes the same LLM call as a real run. --repo is not required when
    --dry-run is set.

    A change to a dlt table or column lists what reads it for review by hand. It
    opens no PR, so it needs no repo, GitHub token or dbt project.
    """
    ws = _load_workspace()
    resolved_repo = repo or (ws.dbt.repo if ws.dbt else None)
    resolved_project_dir = dbt_project_dir or (ws.dbt.project_dir if ws.dbt else None)
    resolved_repo_subdir = repo_subdir or (ws.dbt.repo_subdir if ws.dbt else None)
    resolved_base_branch = base_branch or (ws.dbt.base_branch if ws.dbt else "main")

    if not dry_run and not resolved_repo and not is_ingestion_id(entity):
        err_console.print(
            "[red]Error:[/red] --repo is required unless using --dry-run.\n"
            "  Set it via flag or add [bold]connectors.dbt.repo[/bold] to .puxti.yml."
        )
        raise typer.Exit(1)
    _run(
        _run_capture(
            entity=entity,
            before=before,
            after=after,
            description=description,
            repo=resolved_repo,
            base_branch=resolved_base_branch,
            dbt_project_dir=resolved_project_dir,
            repo_subdir=resolved_repo_subdir,
            dry_run=dry_run,
        ),
        command="capture",
    )


async def _run_capture(
    entity: str,
    before: str,
    after: str,
    description: str,
    repo: str | None,
    base_branch: str,
    dbt_project_dir: str | None,
    repo_subdir: str | None = None,
    dry_run: bool = False,
) -> None:
    # A change to a dlt table or column. Connectors find the changed model by its
    # name, which would match an unrelated dbt model, so none of them runs, and
    # nothing below that serves a dbt diff or a PR is needed.
    from_ingestion = is_ingestion_id(entity)

    project_dir = dbt_project_dir or settings.dbt_project_dir
    if not project_dir and not from_ingestion:
        err_console.print(
            "[red]Error:[/red] dbt project directory not configured. "
            "Pass --dbt-project-dir or set DBT_PROJECT_DIR."
        )
        raise typer.Exit(1)

    if not dry_run and not from_ingestion and not settings.github_token:
        err_console.print("[red]Error:[/red] GitHub token not configured. Set GITHUB_TOKEN.")
        raise typer.Exit(1)

    if not dry_run and not from_ingestion:
        gh_check = GitHubConnector(config={"repo": repo, "token": settings.github_token})
        if not await gh_check.health_check():
            err_console.print(
                f"[red]Error:[/red] GitHub token does not have write access to `{repo}`. "
                "Check token scope and repository permissions."
            )
            raise typer.Exit(1)

    event = ChangeEvent(
        type=ChangeType.STRUCTURAL,
        source_entity_id=entity,
        change={"before": {"name": before}, "after": {"name": after}},
    )

    # Refuse a rename onto an existing column before the LLM call, so it costs
    # nothing and saves no enrichment for a rename that will not happen.
    try:
        if not from_ingestion:
            DbtConnector(config={"project_dir": project_dir}).check_column_rename(
                entity, before, after
            )
    except ColumnRenameCollisionError as exc:
        _refuse_rename(exc)

    graph = KnowledgeGraph()
    try:
        await graph.connect()

        # Validate entity exists in graph — warn if not found, but don't block.
        # get_structural_dependents will fall back to name-based resolution,
        # so the LLM still gets correct lineage context in most cases.
        entity_in_graph = await graph.get_entity_by_id(entity)
        if not entity_in_graph and from_ingestion:
            # No name fallback for dlt: without the table there is nothing to follow,
            # and "nothing reads it" would hide a mistyped ID.
            table_id = ingestion_table_id(entity)
            if not await graph.get_entity_by_id(table_id):
                err_console.print(
                    f"[red]Error:[/red] dlt table [bold]{escape(table_id)}[/bold] is not in the "
                    "Knowledge Graph. Check the ID with [bold]puxti describe[/bold], or run "
                    "[bold]puxti scan[/bold] if the table is new."
                )
                raise typer.Exit(1)
            console.print(
                f"[yellow]Note:[/yellow] Column [bold]{escape(entity)}[/bold] is not in the "
                f"Knowledge Graph. Listing what reads its table, {escape(table_id)}."
            )
        elif not entity_in_graph:
            # Try the parent model entity (strip column suffix) as a hint
            parent_id = entity.rsplit(".", 1)[0] if "." in entity else None
            parent_hint = ""
            if parent_id:
                parent_entity = await graph.get_entity_by_id(parent_id)
                if parent_entity:
                    parent_hint = (
                        f" For more precise results, use the model entity ID: "
                        f"[bold]{escape(parent_id)}[/bold]"
                    )
            console.print(
                f"[yellow]Note:[/yellow] Entity [bold]{escape(entity)}[/bold] not found in the "
                f"Knowledge Graph — resolving lineage by model name. "
                f"Run [bold]puxti describe[/bold] to see canonical entity IDs." + parent_hint
            )

        capture = SemanticCapture()

        # --dry-run: show the cost estimate, then run the capture and propagation
        # as usual but stop before any write (Knowledge Graph or GitHub).
        # Build the same prompt the real capture sends — including the full
        # known-entity-ID list — so the estimate matches what will be billed.
        if dry_run:
            existing_definition = await graph.get_latest_definition(event.source_entity_id)
            semantic_dependents = await graph.get_semantic_dependents(event.source_entity_id)
            structural_dependents = await graph.get_structural_dependents(event.source_entity_id)
            all_entity_ids = await graph.get_all_entity_ids()
            user_message = _build_user_message(
                event=event,
                user_input=description,
                existing_definition=(
                    existing_definition.description if existing_definition else None
                ),
                semantic_dependent_names=[e.name for e in semantic_dependents],
                structural_dependent_names=[e.name for e in structural_dependents],
                known_entity_ids=all_entity_ids,
            )
            with console.status("[bold]Counting tokens...[/bold]"):
                estimate = await capture.estimate_cost(user_message)
            approx = "" if estimate["tokens_exact"] else " (approximate)"
            cost_line = (
                f"Est. cost:              ${estimate['estimated_cost_usd']:.4f} USD"
                if estimate["estimated_cost_usd"] is not None
                else f"Est. cost:              {COST_UNKNOWN_HINT}"
            )
            console.print(
                Panel(
                    f"Input tokens:           {estimate['input_tokens']:,}{approx}\n"
                    f"Est. output tokens:     {estimate['estimated_output_tokens']:,}\n"
                    f"{cost_line}",
                    title="[bold]Dry run — cost estimate[/bold]",
                    border_style="yellow",
                )
            )

        # Step 1 — semantic capture
        try:
            with console.status("[bold]Capturing semantic meaning...[/bold]"):
                semantic_event, commit_to_graph = await capture.capture(event, description, graph)
        except RuntimeError as exc:
            err_console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc

        # LLM output is data, not markup: escape it so `[...]` renders literally.
        console.print("\n[bold]Enriched definition:[/bold]")
        console.print(f"  {escape(semantic_event.semantic_context)}")
        if semantic_event.affected_entity_ids:
            console.print("\n[bold]Affected entities:[/bold]")
            for eid in semantic_event.affected_entity_ids:
                console.print(f"  • {escape(eid)}")
        if semantic_event.reasoning:
            console.print(
                f"\n[bold]Reasoning:[/bold] {escape(semantic_event.reasoning[:200])}"
                + ("…" if len(semantic_event.reasoning) > 200 else "")
            )

        if dry_run:
            console.print(
                "\n[yellow]Dry run:[/yellow] enrichment not saved to the Knowledge Graph."
            )
        else:
            if _confirm(
                "\nSave this enrichment to the Knowledge Graph? ([bold]y[/bold]=yes, n=skip) > "
            ):
                await commit_to_graph()
                console.print("[green]✓[/green] Enrichment saved to Knowledge Graph.")
            else:
                console.print("[yellow]Skipping Knowledge Graph update.[/yellow]")

        # Step 2 — propagation. A dlt change only lists what reads the table, for
        # review by hand. Otherwise dbt is built here (its project_dir resolution
        # is flag/env-driven); every other configured producer comes from the
        # registry.
        with console.status("[bold]Generating diffs...[/bold]"):
            ws_for_propagation = _load_workspace()
            if from_ingestion:
                readers = await ingestion_readers(graph, entity)
                results = [
                    PropagationResult(
                        change_event_id=semantic_event.change_event_id,
                        connector=INGESTION_CONNECTOR,
                        target_entity_id=entity,
                        diffs=[],
                        unverified_entities=readers,
                    )
                ]
            else:
                dbt = DbtConnector(config={"project_dir": project_dir})
                connectors = [dbt] + [
                    c for c in build_configured_connectors(ws_for_propagation) if c.name != "dbt"
                ]
                try:
                    results = await PropagationEngine(connectors=connectors).propagate(
                        semantic_event
                    )
                except ColumnRenameCollisionError as exc:
                    # Only the source model refuses: dependents come back unverified.
                    _refuse_rename(exc)

        if from_ingestion and not readers:
            console.print(
                "[yellow]No diffs generated.[/yellow] Nothing in the Knowledge Graph reads "
                "this dlt table, directly or through a dbt source. If something does, check "
                "connectors.dlt.dataset_name and re-run [bold]puxti scan[/bold]."
            )
            return

        # The cross-project hint applies whenever nothing produced a diff, even
        # when another connector (e.g. bi) still listed entities for review.
        if not from_ingestion and not any(r.diffs for r in results):
            affected = semantic_event.affected_entity_ids or []
            # Detect cross-project case: affected dbt entities belong to a
            # different dbt project than the one currently configured. Only
            # dbt-shaped IDs carry a project segment in position 1.
            dbt_projects = {
                eid.split(".")[1]
                for eid in affected
                if eid.split(".")[0] in ("model", "source") and len(eid.split(".")) >= 2
            }
            current = _dbt_project_name(dbt) if dbt_projects else None
            foreign_projects = dbt_projects - {current} if current is not None else set()
            if foreign_projects:
                projects_hint = ", ".join(f"`{escape(p)}`" for p in sorted(foreign_projects))
                console.print(
                    f"[yellow]No diffs generated.[/yellow] The affected models belong to "
                    f"a different dbt project ({projects_hint}). Re-run with "
                    f"[bold]--dbt-project-dir[/bold] pointing to that project's root."
                )
            elif not results:
                console.print(
                    "[yellow]No diffs generated.[/yellow] "
                    "No files reference this entity in the configured dbt project."
                )
            if not results:
                return

        # Rebase diff paths onto each connector's repo layout. Diff paths come
        # back relative to the connector's own project root; the PR needs them
        # relative to the repo root.
        def _repo_prefix(connector_name: str) -> str:
            cfg = ws_for_propagation.get(connector_name)
            if connector_name == "dbt":
                # resolved at command level: flag beats .puxti.yml
                parts = [repo_subdir]
            elif connector_name == "airflow":
                # airflow diff paths are relative to the dags dir
                parts = [
                    cfg.repo_subdir if cfg else None,
                    cfg.extras.get("dags_dir", "dags") if cfg else "dags",
                ]
            else:
                parts = [cfg.repo_subdir if cfg else None]
            return "/".join(p.strip("/") for p in parts if p and p.strip("/"))

        for result in results:
            prefix = _repo_prefix(result.connector)
            if not prefix:
                continue
            for diff in result.diffs:
                diff.file_path = f"{prefix}/{diff.file_path}"

        # A result with no diffs is a manual-review outcome (unverified models
        # only): list it below, but never branch or open a PR for it.
        actionable = [r for r in results if r.diffs]
        if actionable:
            total_files = sum(len(r.diffs) for r in actionable)
            console.print(
                f"[green]✓[/green] Generated {total_files} file diff(s) "
                f"across {len(actionable)} connector(s)."
            )

        all_unverified = [item for r in results for item in r.unverified_entities]
        if all_unverified:
            column_name = semantic_event.change.get("before", {}).get("name", "")
            console.print(
                f"[yellow]⚠ {len(all_unverified)} entity record(s) were flagged as potentially "
                "affected but could not be safely propagated.[/yellow]"
            )
            reasons = {item.reason for item in all_unverified}
            if reasons - {UnverifiedReason.BI_SPEC_MANUAL, UnverifiedReason.INGESTION_CHANGE}:
                console.print(
                    "  Puxti could not confirm the "
                    f"`{escape(column_name)}` column in these entities traces back to the "
                    "renamed source — this can happen with non-standard dbt layering, "
                    "shared column names, or table names that differ from their entity "
                    "name (e.g. Prisma @@map)."
                )
            if UnverifiedReason.BI_SPEC_MANUAL in reasons:
                console.print(
                    "  BI specs read the changed entity; Puxti does not edit specs yet, "
                    "so update them by hand."
                )
            if UnverifiedReason.INGESTION_CHANGE in reasons:
                console.print(
                    "  These read the dlt table, directly or through a dbt source. Puxti has not "
                    f"checked whether they use `{escape(column_name)}`, and does not edit them yet."
                )
            console.print("  Review manually:")
            for item in all_unverified:
                detail = f" ({item.detail})" if item.detail else ""
                console.print(
                    f"  • {item.entity_id}: {item.reason.description}{detail}",
                    markup=False,
                    highlight=False,
                )

        if not actionable:
            console.print(
                "[yellow]No PR opened.[/yellow] No diffs were generated; every affected "
                "model needs manual review (listed above)."
            )
            return

        for result in actionable:
            console.print(Text(f"\n{result.connector} diffs:", style="bold"))
            _print_diffs(result.diffs)

        if dry_run:
            console.print(
                f"\n[yellow]Dry run:[/yellow] {len(actionable)} pull request(s) would be "
                "opened. Nothing was written."
            )
            return

        if not _confirm(
            f"\nOpen {len(actionable)} pull request(s)? ([bold]y[/bold]=yes, n=cancel) > "
        ):
            console.print("[yellow]No PR opened.[/yellow] Cancelled before creating branches.")
            return

        # Step 3 — open PRs (one per connector, each to its configured repo)
        # Track opened PRs so each can reference the others as companion PRs.
        opened: list[tuple[str, str, str, GitHubConnector]] = []  # (connector, repo, pr_url, gh)

        with console.status("[bold]Opening GitHub PR...[/bold]"):
            for result in actionable:
                # Each connector PRs to its own configured repo; anything
                # without one falls back to the dbt repo from --repo/.puxti.yml.
                result_cfg = ws_for_propagation.get(result.connector)
                if result.connector != "dbt" and result_cfg and result_cfg.repo:
                    pr_repo = result_cfg.repo
                    pr_base_branch = result_cfg.base_branch
                else:
                    pr_repo = repo
                    pr_base_branch = base_branch
                gh = GitHubConnector(
                    config={
                        "repo": pr_repo,
                        "token": settings.github_token,
                        "base_branch": pr_base_branch,
                    }
                )
                companions_so_far = [(c, r, u) for c, r, u, _ in opened]
                updated = await gh.open_pr(result, semantic_event, companions=companions_so_far)
                opened.append((result.connector, pr_repo, updated.pr_url, gh))
                file_list = ", ".join(f"`{d.file_path}`" for d in updated.diffs)
                console.print(
                    Panel(
                        f"[bold green]PR opened:[/bold green] {updated.pr_url}\nFiles: {file_list}",
                        title="[bold]Puxti[/bold]",
                        border_style="green",
                    )
                )

            # Patch earlier PRs to add companion references to PRs opened after them
            if len(opened) > 1:
                for i, (connector, pr_repo, pr_url, gh) in enumerate(opened[:-1]):
                    later = [(c, r, u) for c, r, u, _ in opened[i + 1 :]]
                    await gh.add_companion_note(pr_url, later, this_connector=connector)

    finally:
        await graph.close()


def _refuse_rename(exc: ColumnRenameCollisionError) -> NoReturn:
    """Report a refused rename and exit; nothing has been written or opened."""
    err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
    err_console.print("No diffs were generated and no PR was opened.")
    raise typer.Exit(1) from exc


def _dbt_project_name(dbt: DbtConnector) -> str | None:
    """The configured dbt project's name, or None without a manifest. Another
    connector (bi) can list entities for review when dbt read nothing, so the
    cross-project hint must not fail on a missing manifest."""
    try:
        return dbt.get_project_name()
    except FileNotFoundError:
        return None
