"""`puxti scan` — bootstrap the Knowledge Graph from the configured producers."""

import logging
import subprocess
from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape
from rich.panel import Panel

from puxti.cli._app import app
from puxti.cli._shared import _load_workspace, _run, console, err_console
from puxti.connectors.base import BaseConnector
from puxti.connectors.registry import build_configured_connectors
from puxti.core.git_state import GitCheckout, git_env
from puxti.core.graph import GraphStore, KnowledgeGraph
from puxti.core.ingestion import CONNECTOR as INGESTION_CONNECTOR
from puxti.core.ingestion import match_ingestion_sources
from puxti.core.resolution import build_reference_index
from puxti.core.scanner import SemanticScanner
from puxti.core.staleness import (
    Fingerprints,
    check_staleness,
    checkout_head,
    connector_project,
    fingerprint_all,
    graph_kind,
    scan_checkout,
)
from puxti.llm import COST_UNKNOWN_HINT
from puxti.models import EntityType, ScanRun
from puxti.settings import settings
from puxti.workspace import WorkspaceConfig

#: Exit code for `scan --if-changed --dry-run` when a rescan is needed, so CI
#: can tell "stale" from "up to date" (0) and from an error (1).
EXIT_RESCAN_NEEDED = 3

logger = logging.getLogger(__name__)


@app.command()
def scan(
    dbt_project_dir: Optional[str] = typer.Option(
        None,
        "--dbt-project-dir",
        help="Path to dbt project root (overrides .puxti.yml and DBT_PROJECT_DIR)",
    ),
    interactive: bool = typer.Option(
        False,
        "--interactive",
        "-i",
        help="Confirm each definition one by one (slower, higher accuracy).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Estimate token count and cost without running the scan."
    ),
    if_changed: bool = typer.Option(
        False,
        "--if-changed",
        help="Skip the scan (exit 0) when no connector's inputs changed since the last "
        "completed scan. With --dry-run, exit 3 when a rescan is needed.",
    ),
    allow_branch: bool = typer.Option(
        False,
        "--allow-branch",
        help="Scan into a shared Postgres graph from a branch other than base_branch.",
    ),
) -> None:
    """Populate the Knowledge Graph so puxti can propagate changes safely.

    Scans every producer connector configured in .puxti.yml (dbt, prisma,
    sql_views, bi, dlt — plus --dbt-project-dir/DBT_PROJECT_DIR for dbt), extracts all
    entities and lineage, infers starter definitions via LLM, and proposes
    semantic edges. Table references that cross connectors (e.g. a SQL view
    reading a Prisma-managed table) are resolved into lineage edges, and each dbt
    source is linked to the dlt table it reads.

    dbt MetricFlow metrics become metric entities (metric.<project>.<name>)
    whose definitions come from their YAML, no LLM; a definition someone wrote
    is never overwritten.

    Two modes:
    - Default (auto): generates all definitions in one pass, shows a summary,
      you confirm everything at once before anything is written.
    - Interactive (--interactive): walks through each model one by one,
      you confirm or edit each definition before moving to the next.

    --if-changed compares a content hash of every connector's inputs (dbt
    manifest and model SQL, schema.prisma, SQL view files, DAG files, BI spec
    files, dlt schema files) with the last completed scan, and skips when all of
    them match. Use it from a git hook or CI.

    A shared Postgres graph (DATABASE_URL) is the team's reference, so scan
    refuses to write to it from any branch other than a connector's base_branch
    (default main). --allow-branch overrides this; --dry-run is always allowed.

    Nothing is written to the Knowledge Graph without your explicit confirmation.
    Run this before using `puxti redefine`.
    """
    ws = _load_workspace()
    resolved_project_dir = dbt_project_dir or (ws.dbt.project_dir if ws.dbt else None)
    _run(
        _run_scan(
            dbt_project_dir=resolved_project_dir,
            interactive=interactive,
            dry_run=dry_run,
            if_changed=if_changed,
            allow_branch=allow_branch,
        ),
        command="scan",
    )


async def _rescan_reasons(graph: GraphStore, fingerprints: Fingerprints) -> list[str]:
    """Why a rescan is needed; empty means every connector is unchanged since
    its last completed scan. An empty graph always needs a scan."""
    return (await check_staleness(graph, fingerprints)).reasons


async def _report_staleness(
    fingerprints: Fingerprints,
    read_only: bool,
) -> bool:
    """Print whether a rescan is needed and return True when it is. With
    `read_only`, the graph is inspected without creating it or its schema."""
    graph = KnowledgeGraph()
    try:
        await graph.connect(read_only=read_only)
        reasons = await _rescan_reasons(graph, fingerprints)
    finally:
        await graph.close()
    if not reasons:
        console.print(
            "[green]✓[/green] No changes since the last scan "
            f"({', '.join(c.name for c, _ in fingerprints)}). Skipping."
        )
        return False
    console.print("[bold]Rescan needed:[/bold]")
    for reason in reasons:
        console.print(f"  • {reason}", markup=False)
    return True


async def _record_scan_runs(
    graph: GraphStore,
    fingerprints: Fingerprints,
    incomplete: set[str],
    checkouts: dict[str, GitCheckout | None],
) -> None:
    for connector, fp in fingerprints:
        if fp is not None and connector.name not in incomplete:
            checkout = checkouts.get(connector.name)
            await graph.record_scan_run(
                ScanRun(
                    connector=connector.name,
                    source=fp.source,
                    project=connector_project(connector),
                    fingerprint=fp.digest,
                    inputs_digest=fp.inputs_digest,
                    settings_digest=fp.settings_digest,
                    puxti_version=fp.puxti_version,
                    git_commit=checkout.commit if checkout else None,
                    git_branch=checkout.branch if checkout else None,
                )
            )


async def _run_scan(
    dbt_project_dir: str | None,
    interactive: bool,
    dry_run: bool = False,
    if_changed: bool = False,
    allow_branch: bool = False,
) -> None:
    project_dir = dbt_project_dir or settings.dbt_project_dir
    ws = _load_workspace()
    connectors = build_configured_connectors(ws, dbt_project_dir=project_dir)

    if not connectors:
        err_console.print(
            "[red]Error:[/red] no producer connectors configured. "
            "Pass --dbt-project-dir, set DBT_PROJECT_DIR, or configure "
            "connectors in .puxti.yml."
        )
        raise typer.Exit(1)

    # A write to a shared graph is checked against the git branch before the
    # graph is opened for writing: even a connect can create the schema.
    # --if-changed first checks staleness read-only, so an up-to-date graph
    # skips quietly from any branch.
    guarded = not dry_run and not allow_branch and graph_kind(KnowledgeGraph()) == "shared"
    if guarded and not if_changed:
        _guard_shared_graph(ws, connectors)

    # Fingerprinted before scanning, so an edit made mid-scan reads as a change
    # on the next --if-changed run instead of being recorded as scanned.
    # A plain dry run neither checks nor records, so it skips the hashing.
    # The checkout is read before and after the fingerprints, and recorded
    # only when HEAD did not move between: the commit then describes the
    # files that were fingerprinted.
    heads = {} if dry_run else {c.name: checkout_head(c) for c in connectors}
    fingerprints = fingerprint_all(connectors) if if_changed or not dry_run else []
    checkouts = (
        {}
        if dry_run
        else {
            c.name: scan_checkout(c, fp, heads[c.name]) for c, fp in fingerprints if fp is not None
        }
    )

    rescan_needed = False
    if if_changed:
        if not await _report_staleness(fingerprints, read_only=dry_run or guarded):
            return
        rescan_needed = True
        if guarded:
            _guard_shared_graph(ws, connectors)

    scanner = SemanticScanner()

    if dry_run:
        total_cost: float | None = 0.0
        for connector in connectors:
            status_text = f"[bold]Reading {connector.name} sources and counting tokens...[/bold]"
            with console.status(status_text):
                estimate = await scanner.estimate_scan_cost(connector)
            approx = "" if estimate["tokens_exact"] else " (approximate)"
            cost_line = (
                f"Est. cost:              ${estimate['estimated_cost_usd']:.4f} USD"
                if estimate["estimated_cost_usd"] is not None
                else f"Est. cost:              {COST_UNKNOWN_HINT}"
            )
            if estimate["estimated_cost_usd"] is None:
                total_cost = None
            elif total_cost is not None:
                total_cost += estimate["estimated_cost_usd"]
            console.print(
                Panel(
                    f"Models to define:       {estimate['models']}\n"
                    f"Total entities:         {estimate['entities_total']}\n"
                    f"\n"
                    f"Definition calls\n"
                    f"  Input tokens:         {estimate['def_input_tokens']:,}\n"
                    f"  Est. output tokens:   {estimate['def_est_output_tokens']:,}\n"
                    f"\n"
                    f"Edge proposal call\n"
                    f"  Input tokens:         {estimate['edges_input_tokens']:,}\n"
                    f"  Est. output tokens:   {estimate['edges_est_output_tokens']:,}\n"
                    f"\n"
                    f"Total input tokens:     {estimate['total_input_tokens']:,}{approx}\n"
                    f"Total est. output:      {estimate['total_est_output_tokens']:,}\n"
                    f"{cost_line}",
                    title=f"[bold]Dry run — {connector.name} cost estimate[/bold]",
                    border_style="yellow",
                )
            )
        if len(connectors) > 1 and total_cost is not None:
            console.print(f"[bold]Total est. cost:[/bold] ${total_cost:.4f} USD")
        if rescan_needed:
            raise typer.Exit(EXIT_RESCAN_NEEDED)
        return

    reference_index = await _reference_index(connectors)

    graph = KnowledgeGraph()
    try:
        await graph.connect()
        # Before anything is written: drop the runs of every connector about to
        # scan, from this checkout and any other of the same project. A scan
        # that fails or comes back incomplete then leaves nothing to skip on.
        for connector in connectors:
            await graph.invalidate_scan_runs(connector.name, connector_project(connector))
        await _clear_ingestion_links(connectors, graph)
        incomplete = await _scan_connectors(
            scanner, connectors, graph, interactive, reference_index
        )

        await _link_ingestion(connectors, graph)

        # Reconcile proposed metrics once, after every connector — a proposed
        # metric can bind to an entity produced by any of them.
        await _reconcile_proposed(graph, interactive)

        # Every connector scanned without error: record what was scanned, so
        # the next --if-changed run can skip. Recorded even when definitions
        # were declined, since entities and lineage were written regardless.
        # A connector whose edge proposals were truncated or skipped is not
        # recorded: the scanner just asked for a re-run, which --if-changed must
        # not skip.
        await _record_scan_runs(graph, fingerprints, incomplete, checkouts)
    finally:
        await graph.close()


class _GitError(Exception):
    """git is missing, or refused to run in a directory for a reason other than
    the directory not being a repository."""


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in `cwd`, against the repository holding it, with untranslated
    messages so its diagnostics can be matched. Raises _GitError when git itself
    cannot run."""
    env = git_env()
    env["LC_ALL"] = "C"
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise _GitError("git is not installed") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitError(f"git failed: {exc}") from exc


def _base_branches(ws: WorkspaceConfig) -> list[str]:
    """The base_branch of every configured connector, or main with none."""
    branches = sorted({str(cfg.base_branch or "main") for _, cfg in ws.configured()})
    return branches or ["main"]


def _project_dirs(connectors: list[BaseConnector]) -> list[Path]:
    """The existing directories the connectors read from (project_dir, or an
    Airflow connector's dags_dir), the current directory for a connector with
    neither. A missing directory is left to the connector to report."""
    dirs: list[Path] = []
    for connector in connectors:
        root = connector.config.get("project_dir") or connector.config.get("dags_dir")
        path = Path(root or ".").resolve()
        if path.is_dir() and path not in dirs:
            dirs.append(path)
    return dirs


def _checkout_problem(path: Path, bases: list[str]) -> str | None:
    """Why the git checkout at `path` is not on a base branch, or None when it
    is. A detached HEAD (common in CI) counts as a base branch when its commit
    is in origin/<base_branch>'s history. Raises _GitError when git cannot
    tell, and returns None with a warning outside a git repository."""
    top = _git(path, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        if "not a git repository" in top.stderr:
            err_console.print(
                f"[yellow]Warning:[/yellow] {escape(str(path))} is not in a git repository, "
                "so scan cannot check that it runs from the base branch "
                f"({escape(', '.join(bases))}) before writing to the shared Postgres graph."
            )
            return None
        detail = top.stderr.strip().splitlines()[0] if top.stderr.strip() else "unknown error"
        raise _GitError(f"git cannot read {path}: {detail}")
    repo = top.stdout.strip()

    branch = _git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode == 0:
        name = branch.stdout.strip()
        return None if name in bases else f"branch {name!r} in {repo}"

    head = _git(path, "rev-parse", "--short=12", "HEAD").stdout.strip() or "unknown"
    missing = []
    for base in bases:
        ref = f"refs/remotes/origin/{base}"
        if _git(path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode != 0:
            missing.append(f"origin/{base}")
        elif _git(path, "merge-base", "--is-ancestor", "HEAD", ref).returncode == 0:
            return None
    note = f"; {', '.join(missing)} not fetched" if missing else ""
    return f"a detached HEAD ({head}) in {repo} that is not on {' or '.join(bases)}{note}"


def _guard_shared_graph(ws: WorkspaceConfig, connectors: list[BaseConnector]) -> None:
    """Refuse to scan a shared graph unless every scanned project's checkout is
    on a base branch."""
    bases = _base_branches(ws)
    try:
        problems = [p for d in _project_dirs(connectors) if (p := _checkout_problem(d, bases))]
    except _GitError as exc:
        err_console.print(
            f"[red]Error:[/red] cannot check the git branch before writing to the shared "
            f"Postgres graph (DATABASE_URL): {escape(str(exc))}.\n"
            "Fix git access, or pass --allow-branch to scan without the check."
        )
        raise typer.Exit(1) from exc
    if not problems:
        return

    err_console.print(
        f"[red]Error:[/red] refusing to scan from {escape(', '.join(problems))} into the "
        "shared Postgres graph (DATABASE_URL).\n"
        f"The shared graph is the team's reference, refreshed from {escape(' or '.join(bases))}. "
        "A scan from another branch would write that branch's entities, lineage and "
        "definitions into it, and replace the base branch's scan record.\n"
        "Check out the base branch, run `puxti scan --dry-run` to only estimate, or "
        "pass --allow-branch to scan anyway (for example into a per-branch database)."
    )
    raise typer.Exit(1)


async def _reference_index(connectors: list[BaseConnector]) -> dict[str, str] | None:
    """Cross-connector reference resolution, built from every producer's entities
    so `sqlref.` placeholder edges resolve at write time. BI specs always reference
    dbt, so with `bi` scanned alone the index is still built: every dbt reference
    then stays unresolved and scan says so. None when nothing can reference
    another connector."""
    if len(connectors) < 2 and not any(c.name == "bi" for c in connectors):
        return None
    all_entities = []
    for connector in connectors:
        all_entities.extend(await connector.extract_entities())
    return build_reference_index(all_entities)


async def _scan_connectors(
    scanner: SemanticScanner,
    connectors: list[BaseConnector],
    graph: GraphStore,
    interactive: bool,
    reference_index: object,
) -> set[str]:
    """Scan each connector in turn; return the names of those whose edge
    proposals were incomplete (truncated by the token limit, or a batch skipped
    for an unusable response)."""
    mode = "interactive" if interactive else "auto"
    incomplete: set[str] = set()
    for connector in connectors:
        console.print(f"\n[bold]Scanning {connector.name}[/bold] ({mode} mode)")
        result = await scanner.scan(
            connector,
            graph,
            interactive=interactive,
            console=console,
            reference_index=reference_index,
        )
        console.print(
            f"\n[green]✓[/green] {connector.name} scan complete: "
            f"{result.entities_upserted} entities, "
            f"{result.definitions_written} definitions, "
            f"{result.semantic_edges_written} semantic edges written."
        )
        if result.edge_batches_truncated or result.edge_batches_failed:
            incomplete.add(connector.name)
    return incomplete


async def _clear_ingestion_links(connectors: list[BaseConnector], graph: GraphStore) -> None:
    """Drop the links this scan's entities had to dlt tables; the scan writes them
    again. Upserting alone would keep a link that a dataset_name fix made wrong.
    Limited to these entities, so another project in the graph keeps its links."""
    if not any(c.name == INGESTION_CONNECTOR for c in connectors):
        return
    from_ids = [
        e.id
        for connector in connectors
        if connector.name != INGESTION_CONNECTOR
        for e in await connector.extract_entities()
    ]
    await graph.delete_ingestion_links(from_ids)


async def _link_ingestion(connectors: list[BaseConnector], graph: GraphStore) -> None:
    """Link each dbt source to the dlt table it reads, and name the dlt tables no
    source reads. Does nothing without a dlt connector."""
    if not any(c.name == INGESTION_CONNECTOR for c in connectors):
        return
    entities = []
    for connector in connectors:
        if connector.name in ("dbt", INGESTION_CONNECTOR):
            entities.extend(await connector.extract_entities())
    match = match_ingestion_sources(entities)
    for edge in match.edges:
        await graph.upsert_edge(edge)

    linked = len({e.from_entity_id for e in match.edges})
    console.print(f"\n[green]✓[/green] Linked {linked} dbt source(s) to dlt tables.")
    if match.no_dataset:
        names = ", ".join(f"`{escape(s)}`" for s in match.no_dataset)
        console.print(
            f"[yellow]⚠[/yellow]  No dataset is set for dlt schema(s) {names}, so their tables "
            "are not linked. Set connectors.dlt.dataset_name in .puxti.yml."
        )
    for ids, why in (
        (match.unmatched, "read by no dbt source"),
        (match.ambiguous, "matched by dbt sources in more than one database, so not linked"),
    ):
        if ids:
            names = ", ".join(f"`{escape(i)}`" for i in ids)
            console.print(f"[yellow]⚠[/yellow]  {len(ids)} dlt table(s) {why}: {names}.")


def _build_name_index(entities: list) -> dict[str, str]:
    """Lowercase bare name → entity ID, dropping names claimed by more than one
    entity. Mirrors core.resolution.build_reference_index's ambiguous-drop rule
    ("dangling beats silently wrong"); kept separate because that function reads
    entity.metadata, which the graph does not persist."""
    _AMBIGUOUS = object()
    index: dict[str, object] = {}
    for e in entities:
        key = e.name.lower()
        existing = index.get(key)
        if existing is None:
            index[key] = e.id
        elif existing != e.id:
            index[key] = _AMBIGUOUS
    return {k: v for k, v in index.items() if v is not _AMBIGUOUS}


async def _reconcile_proposed(graph: GraphStore, interactive: bool) -> None:
    """Offer to bind proposed metrics to scanned entities with a matching name.

    Never binds without confirmation. Exact (case-insensitive) name matches only;
    anything scan cannot match stays unbound and is bound explicitly with
    `puxti bind`.

    A scanned metric with the proposed metric's name wins over a model, view or
    table with the same name (jaffle-shop has both an `orders` metric and an
    `orders` model). Names shared by two metrics stay unmatched."""
    proposed = await graph.get_proposed_entities()
    if not proposed:
        return

    # A metric is never computed in the ingestion layer, and a dlt table shares its
    # name with the dbt source reading it, which would make both ambiguous.
    candidates = [
        e
        for e in await graph.get_reconcile_candidates()
        if e.source_connector != INGESTION_CONNECTOR
    ]
    metrics = [e for e in candidates if e.type == EntityType.METRIC]
    metric_names = {e.name.lower() for e in metrics}
    metric_index = _build_name_index(metrics)
    other_index = _build_name_index([e for e in candidates if e.type != EntityType.METRIC])

    matches = []
    for p in proposed:
        key = p.name.lower()
        index = metric_index if key in metric_names else other_index
        if key in index:
            matches.append((p, index[key]))

    if not matches:
        console.print(
            f"\n[dim]{len(proposed)} proposed metric(s) still unbound: no scanned entity "
            f"matches by name. Bind explicitly with `puxti bind --proposed <id> --to <id>`.[/dim]"
        )
        return

    console.print(f"\n[bold]Proposed metrics matched to scanned entities ({len(matches)}):[/bold]")
    for p, target_id in matches:
        console.print(f"  [cyan]{p.name}[/cyan] [dim]({p.id})[/dim] → [cyan]{target_id}[/cyan]")

    confirmed: list[tuple] = []
    if interactive:
        for p, target_id in matches:
            choice = (
                console.input(
                    f"  [bold]Bind[/bold] {p.name} → {target_id}? "
                    "([green]y[/green]=yes, [red]n[/red]=skip) > "
                )
                .strip()
                .lower()
            )
            if choice == "y":
                confirmed.append((p, target_id))
    else:
        choice = (
            console.input("\n[bold]Bind all?[/bold] ([green]y[/green]=yes, [red]n[/red]=cancel) > ")
            .strip()
            .lower()
        )
        if choice == "y":
            confirmed = matches

    for p, target_id in confirmed:
        await graph.bind_entity(p.id, target_id)

    bound = len(confirmed)
    remaining = len(proposed) - bound
    console.print(f"[green]✓[/green] Bound {bound} proposed metric(s).")
    if remaining:
        console.print(
            f"[dim]{remaining} still unbound. Bind explicitly with "
            f"`puxti bind --proposed <id> --to <id>`.[/dim]"
        )
