"""`puxti health` — check connectivity to all configured services."""

import asyncio
from typing import Optional

import typer

from puxti.cli._app import app
from puxti.cli._shared import _load_workspace, _run, console
from puxti.connectors.airflow import AirflowConnector
from puxti.connectors.dbt import DbtConnector
from puxti.connectors.github import GitHubConnector
from puxti.connectors.registry import build_configured_connectors, build_connector
from puxti.core.staleness import (
    Staleness,
    check_staleness,
    compare_base,
    fingerprint_all,
    graph_kind,
    workspace_base_branch,
)
from puxti.llm import LLMAuthError, LLMBillingError, LLMConfigError, get_backend
from puxti.settings import settings
from puxti.workspace import WorkspaceConfig


@app.command()
def health(
    dbt_project_dir: Optional[str] = typer.Option(
        None, "--dbt-project-dir", help="Path to dbt project root"
    ),
) -> None:
    """Check connectivity to all configured services, and whether the Knowledge
    Graph still matches the configured connectors' files.

    A graph that differs from the files is a warning, never a failure; gate CI
    on it with `puxti scan --if-changed --dry-run`. The freshness lines name the
    commit the graph was scanned from (branch@sha) when git recorded one, and
    for a shared graph whether origin/<branch> has moved past it.
    """
    ws = _load_workspace()
    resolved_project_dir = dbt_project_dir or (ws.dbt.project_dir if ws.dbt else None)
    _run(_run_health(dbt_project_dir=resolved_project_dir, workspace=ws), command="health")


async def _run_health(
    dbt_project_dir: str | None, workspace: WorkspaceConfig | None = None
) -> None:
    all_ok = True
    project_dir = dbt_project_dir or settings.dbt_project_dir
    graph_ready = False

    # Knowledge Graph
    from puxti.core.graph import DEFAULT_DB_PATH, KnowledgeGraph

    if settings.database_url.strip().startswith(("postgres://", "postgresql://")):
        # Actually reach the database — a health check that only inspects the
        # config would report ✓ for a backend every other command then fails on.
        graph = KnowledgeGraph()
        try:
            await asyncio.wait_for(graph.connect(), timeout=5.0)
            console.print("[green]✓[/green] Knowledge Graph  (postgres via DATABASE_URL)")
            graph_ready = True
        except Exception as exc:
            console.print(f"[red]✗[/red] Knowledge Graph  (postgres): {exc}")
            all_ok = False
        finally:
            await graph.close()
    elif DEFAULT_DB_PATH.exists():
        console.print(f"[green]✓[/green] Knowledge Graph  ({DEFAULT_DB_PATH})")
        graph_ready = True
    else:
        console.print(
            "[yellow]–[/yellow] Knowledge Graph  (not initialised — run [bold]puxti scan[/bold])"
        )

    if graph_ready:
        await _report_freshness(workspace, project_dir)

    # LLM API — the backend's auth check consumes no credits
    backend = None
    try:
        backend = get_backend()
    except LLMConfigError as exc:
        console.print(f"[red]✗[/red] LLM provider: {exc}")
        all_ok = False

    if backend is not None:
        if backend.provider == "anthropic":
            label = "Anthropic API key"
            key_hint = "ANTHROPIC_API_KEY"
        else:
            label = f"LLM API key ({backend.provider})"
            key_hint = "LLM_API_KEY"
        if not backend.key_configured:
            console.print(f"[yellow]–[/yellow] {label} ({key_hint} not configured)")
            all_ok = False
        else:
            try:
                await backend.auth_check()
                console.print(f"[green]✓[/green] {label}")
            except LLMAuthError:
                console.print(f"[red]✗[/red] {label}: invalid or expired")
                all_ok = False
            except LLMBillingError:
                console.print(f"[red]✗[/red] {label}: valid but credit balance is too low")
                all_ok = False
            except Exception as exc:
                console.print(f"[red]✗[/red] LLM API ({backend.provider}): {exc}")
                all_ok = False

    # dbt connector
    if project_dir:
        try:
            ok = await DbtConnector(config={"project_dir": project_dir}).health_check()
            if ok:
                console.print("[green]✓[/green] dbt manifest")
            else:
                console.print("[red]✗[/red] dbt manifest not found — run `dbt compile`")
                all_ok = False
        except Exception as exc:
            console.print(f"[red]✗[/red] dbt: {exc}")
            all_ok = False
    else:
        console.print("[yellow]–[/yellow] dbt (DBT_PROJECT_DIR not configured)")

    # Airflow connector
    if workspace and workspace.airflow and workspace.airflow.project_dir:
        from pathlib import Path as _Path

        _dags_subdir = workspace.airflow.extras.get("dags_dir", "dags")
        _dags_dir = str(_Path(workspace.airflow.project_dir) / _dags_subdir)
        try:
            ok = await AirflowConnector(config={"dags_dir": _dags_dir}).health_check()
            if ok:
                console.print(f"[green]✓[/green] Airflow dags dir — {_dags_dir}")
            else:
                console.print(f"[red]✗[/red] Airflow dags dir not found — {_dags_dir}")
                all_ok = False
        except Exception as exc:
            console.print(f"[red]✗[/red] Airflow: {exc}")
            all_ok = False
    elif workspace and workspace.airflow:
        console.print("[yellow]–[/yellow] Airflow (project_dir not set in .puxti.yml)")
    else:
        console.print("[yellow]–[/yellow] Airflow (not configured in .puxti.yml)")

    # Prisma, SQL views, BI spec and dlt connectors — configured via .puxti.yml only
    for conn_name, label, missing_hint in (
        ("prisma", "Prisma schema", "schema.prisma not found"),
        ("sql_views", "SQL views dir", "views directory not found"),
        ("bi", "BI specs dir", "spec folder not found"),
        ("dlt", "dlt schemas", "no readable *.schema.yaml or *.schema.json in schemas_dir"),
    ):
        cfg = workspace.get(conn_name) if workspace else None
        if cfg and cfg.project_dir:
            try:
                connector = build_connector(conn_name, cfg)
                ok = connector is not None and await connector.health_check()
                if ok:
                    console.print(f"[green]✓[/green] {label}")
                else:
                    console.print(f"[red]✗[/red] {label}: {missing_hint}")
                    all_ok = False
            except Exception as exc:
                console.print(f"[red]✗[/red] {label}: {exc}")
                all_ok = False
        elif cfg:
            console.print(f"[yellow]–[/yellow] {label} (project_dir not set in .puxti.yml)")

    # GitHub write access — one check per connector with a repo configured
    if workspace:
        for repo, connector_type in workspace.connector_repos():
            if not settings.github_token:
                console.print(
                    f"[yellow]–[/yellow] GitHub write access — {repo} ({connector_type}): "
                    "GITHUB_TOKEN not configured"
                )
                all_ok = False
                continue
            try:
                gh = GitHubConnector(config={"repo": repo, "token": settings.github_token})
                ok = await gh.health_check()
                if ok:
                    console.print(
                        f"[green]✓[/green] GitHub write access — {repo} ({connector_type})"
                    )
                else:
                    console.print(
                        f"[red]✗[/red] GitHub write access — {repo} ({connector_type}): "
                        "no write permission"
                    )
                    all_ok = False
            except Exception as exc:
                console.print(
                    f"[red]✗[/red] GitHub write access — {repo} ({connector_type}): {exc}"
                )
                all_ok = False

    if not all_ok:
        raise typer.Exit(1)


async def _report_freshness(workspace: WorkspaceConfig | None, project_dir: str | None) -> None:
    """Whether the graph's contents still match the configured connectors'
    files, whichever checkout scanned it. A warning only: a stale graph still
    works, and CI gates on staleness with `puxti scan --if-changed --dry-run`.
    Reads the graph without writing to it."""
    from puxti.core.graph import KnowledgeGraph

    connectors = build_configured_connectors(
        workspace or WorkspaceConfig(), dbt_project_dir=project_dir
    )
    if not connectors:
        return
    graph = KnowledgeGraph()
    try:
        await asyncio.wait_for(graph.connect(read_only=True), timeout=5.0)
        kind = graph_kind(graph)
        fingerprints = fingerprint_all(connectors)
        status = await check_staleness(
            graph, fingerprints, any_source=True, shared=kind == "shared"
        )
        if kind == "shared":
            compare_base(
                status, fingerprints, workspace_base_branch(workspace or WorkspaceConfig())
            )
    except Exception as exc:
        console.print(f"[yellow]–[/yellow] Knowledge Graph freshness: cannot check ({exc})")
        return
    finally:
        await graph.close()
    if status.stale is None:
        console.print("[yellow]–[/yellow] Knowledge Graph freshness: cannot compare")
    elif status.stale and kind == "shared":
        # The team's reference: a branch that differs is expected, and a scan
        # from here would write the branch into it.
        # Only a base at the graph's commit shows the difference is local; a
        # moved or unknown base says nothing about where it comes from.
        cause = ": local changes are not in it" if status.base_moved is False else ""
        console.print(
            f"[yellow]–[/yellow] Knowledge Graph (shared) differs from these files{cause}"
        )
    elif status.stale:
        console.print(
            "[yellow]–[/yellow] Knowledge Graph stale: run [bold]puxti scan[/bold] to refresh it"
        )
    if status.stale is not False:
        for reason in status.reasons:
            console.print(f"    • {reason}", markup=False)
    elif status.scanned_at is not None:
        console.print(
            "[green]✓[/green] Knowledge Graph up to date  "
            f"(scanned {status.scanned_at:%Y-%m-%d %H:%M} UTC)"
        )
    for line in _provenance_lines(status):
        console.print(f"    • {line}", markup=False)


def _provenance_lines(status: Staleness) -> list[str]:
    """Notes, the commit the graph describes, and for a shared graph whether
    its base branch has moved past it. Plain text: branch names and reasons
    come from the graph, so they are printed without markup."""
    lines = list(status.notes)
    if status.commit:
        at = f"{status.branch}@{status.commit[:7]}" if status.branch else status.commit[:7]
        lines.append(f"graph describes {at}")
    if status.base_moved is True:
        lines.append(f"origin/{status.base_branch} has moved past the graph: CI has not rescanned")
    elif status.base_moved is False:
        lines.append(
            f"the graph is at origin/{status.base_branch}: any difference is in this checkout"
        )
    return lines
