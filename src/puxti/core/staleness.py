"""Whether the Knowledge Graph still matches the files it was scanned from.

Every completed `puxti scan` records a fingerprint per connector (see ScanRun).
Comparing those with fingerprints of the files on disk now tells `scan
--if-changed` whether to rescan, and tells the MCP tools and `puxti health`
whether the graph is stale.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from puxti import __version__
from puxti.connectors.base import BaseConnector
from puxti.core.git_state import (
    GitCheckout,
    base_moved,
    checkout_commit,
    head,
    valid_branch,
    valid_commit,
)
from puxti.core.graph import GraphStore
from puxti.models import ScanRun, SourceFingerprint
from puxti.workspace import WorkspaceConfig

logger = logging.getLogger(__name__)

Fingerprints = list[tuple[BaseConnector, SourceFingerprint | None]]

# Config keys that say where the inputs live, not what extraction does with
# them, normalized so identical files in two checkouts (CI and a developer, two
# worktrees) fingerprint the same; `scan --if-changed` still tells the checkouts
# apart by SourceFingerprint.source. The checkout root is always left out. A
# path inside the checkout is kept relative to it, so `views` and
# `/repo/views` hash the same and two different folders still differ; an
# absolute path outside the checkout is machine-specific and left out.
_ROOT_CONFIG_KEYS = frozenset({"project_dir", "dags_dir"})
_PATH_CONFIG_KEYS = frozenset(
    {"schema_path", "views_dir", "specs_dir", "manifest_path", "schemas_dir"}
)


def _portable(config: dict) -> dict:
    root = config.get("project_dir")
    portable: dict = {}
    for key, value in config.items():
        if key in _ROOT_CONFIG_KEYS:
            continue
        if key in _PATH_CONFIG_KEYS and isinstance(value, str | Path):
            path = Path(value)
            if path.is_absolute():
                if root is None:
                    continue
                try:
                    value = path.resolve().relative_to(Path(root).resolve()).as_posix()
                except ValueError:
                    continue  # outside the checkout
            else:
                value = path.as_posix()
        portable[key] = value
    return portable


def connector_fingerprint(
    connector: BaseConnector, connectors: list[BaseConnector]
) -> SourceFingerprint | None:
    """A connector's input fingerprint combined with its config and the puxti
    version, since a settings change (a SQL dialect, a default schema) or an
    upgrade can change what extraction produces from the same files. None
    when the connector cannot produce one; errors mean "cannot tell", which
    always rescans."""
    try:
        fp = connector.source_fingerprint()
    except Exception as exc:
        logger.warning("Cannot fingerprint %s inputs, will rescan: %s", connector.name, exc)
        return None
    if fp is None:
        return None
    # The full connector set is part of every key: cross-connector references
    # resolve only when connectors are scanned together, so scanning Prisma and
    # SQL views separately and then together must not look unchanged.
    config = _portable(connector.config)
    others = sorted(
        json.dumps([c.name, _portable(c.config)], sort_keys=True, default=str) for c in connectors
    )
    settings_key = json.dumps(
        {"config": config, "puxti": __version__, "connectors": others},
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(f"{fp.digest}\0{settings_key}".encode()).hexdigest()
    # The same settings without the version, hashed on their own so a settings
    # change and an upgrade read as separate reasons.
    settings_digest = hashlib.sha256(
        json.dumps({"config": config, "connectors": others}, sort_keys=True, default=str).encode()
    ).hexdigest()
    return SourceFingerprint(
        source=fp.source,
        digest=digest,
        inputs_digest=fp.digest,
        settings_digest=settings_digest,
        puxti_version=__version__,
    )


def fingerprint_all(connectors: list[BaseConnector]) -> Fingerprints:
    return [(c, connector_fingerprint(c, connectors)) for c in connectors]


def connector_project(connector: BaseConnector) -> str:
    """The project a connector's scan runs are recorded under; "" when it names
    none (Prisma, SQL views, Airflow) or its project cannot be read."""
    try:
        return connector.get_project_name()
    except Exception as exc:
        logger.warning("Cannot read %s project name for its scan run: %s", connector.name, exc)
        return ""


def git_paths(connector: BaseConnector, fp: SourceFingerprint) -> list[str]:
    """The paths whose git state a scan of `connector` depends on. dbt reads a
    built manifest, usually ignored by git, so its whole project counts; every
    other connector's fingerprint source is the folder or file it reads."""
    project_dir = connector.config.get("project_dir") if connector.name == "dbt" else None
    return [str(project_dir), fp.source] if project_dir else [fp.source]


def checkout_head(connector: BaseConnector) -> tuple[str | None, str | None] | None:
    """HEAD's commit and branch where `connector` reads, taken before it is
    fingerprinted so `scan_checkout` can tell the checkout did not change
    meanwhile. None when that cannot be read. Never raises."""
    root = connector.config.get("project_dir") or connector.config.get("dags_dir")
    if not root:
        return None
    try:
        return head(root)
    except Exception as exc:
        logger.warning("Cannot read the git HEAD for %s: %s", connector.name, exc)
        return None


def scan_checkout(
    connector: BaseConnector,
    fp: SourceFingerprint,
    before: tuple[str | None, str | None] | None,
) -> GitCheckout | None:
    """The commit a scan of `connector` reads, for its scan run; None outside a
    repository, with uncommitted changes to its inputs, or when HEAD moved
    since `before` (from `checkout_head`), as a branch switch, pull or reset
    by another process while the inputs were fingerprinted would make it.
    Never raises."""
    try:
        checkout = checkout_commit(git_paths(connector, fp))
    except Exception as exc:
        logger.warning("Cannot read the git commit for %s: %s", connector.name, exc)
        return None
    if checkout is None or before is None:
        return None
    if before[0] != checkout.commit or valid_branch(before[1]) != checkout.branch:
        return None
    return checkout


def graph_kind(graph: GraphStore) -> str:
    """Which kind of graph this is: "shared" for Postgres (DATABASE_URL), the
    team's reference that CI refreshes, so a local edit is no reason to rescan
    it; "local" for SQLite."""
    from puxti.core.graph_postgres import PostgresKnowledgeGraph

    return "shared" if isinstance(graph, PostgresKnowledgeGraph) else "local"


@dataclass
class Staleness:
    """Whether the graph matches the connectors' files now.

    `stale` is True when the graph is empty, or a connector's fingerprint
    (files, settings, puxti version) differs from its last completed scan or it
    has none (except a puxti version difference alone on a shared graph,
    which is a note); False when all match; None when nothing proves a change but
    something could not be compared: no connector is configured, or a
    connector's inputs cannot be read.
    `scanned_at` is the oldest of each connector's last completed scan, the
    time the whole graph is at least as fresh as; None when any connector has
    no scan to compare with. `reasons` lists everything that is not known to
    match, which is what `scan --if-changed` rescans on. `notes` lists
    differences that do not make the graph stale (a puxti version difference
    alone on a shared graph).

    `commit` and `branch` are the checkout every connector's last scan read,
    when all of them recorded the same one; None otherwise. `base_branch` and
    `base_moved` are filled by compare_base, for a shared graph only."""

    stale: bool | None
    scanned_at: datetime | None
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    commit: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    base_moved: bool | None = None


#: Reason for a run recorded before its fingerprint's parts were kept apart.
COMBINED_CHANGE = "changed since the last scan (files, connector settings or puxti version)"


def _differences(run: ScanRun, fp: SourceFingerprint) -> tuple[list[str], bool]:
    """What differs between a run and a current fingerprint whose combined
    digests differ, and whether it is the puxti version alone."""
    parts = (run.inputs_digest, run.settings_digest, run.puxti_version)
    current = (fp.inputs_digest, fp.settings_digest, fp.puxti_version)
    if None in parts or None in current:
        return [COMBINED_CHANGE], False
    found = []
    if run.inputs_digest != fp.inputs_digest:
        found.append("files changed since the last scan")
    if run.settings_digest != fp.settings_digest:
        found.append("connector settings changed since the last scan")
    version_differs = run.puxti_version != fp.puxti_version
    if version_differs:
        found.append(f"scanned with puxti {run.puxti_version}, this is puxti {fp.puxti_version}")
    if not found:
        return [COMBINED_CHANGE], False
    return found, version_differs and len(found) == 1


def _shared_value(values: list[str | None]) -> str | None:
    return values[0] if values and all(v == values[0] for v in values) else None


async def check_staleness(
    graph: GraphStore,
    fingerprints: Fingerprints,
    any_source: bool = False,
    shared: bool = False,
) -> Staleness:
    """Compare each connector's current fingerprint with its last completed scan.
    An empty graph is always stale.

    By default a scan counts only when it read the same path (`scan
    --if-changed`). With `any_source`, the last scan of the connector's project
    from any checkout counts and only contents are compared: a shared graph
    scanned in CI, or another worktree's scan, still matches identical files.

    With `shared`, a puxti version difference alone is a note, not a reason:
    the shared graph is what CI's puxti extracted from the same files and
    settings, and a scan from here is not the fix. `scan --if-changed` never
    passes it, so an upgrade still rescans."""
    if not await graph.has_entities():
        return Staleness(stale=True, scanned_at=None, reasons=["the Knowledge Graph is empty"])
    if not fingerprints:
        return Staleness(stale=None, scanned_at=None)
    reasons: list[str] = []
    notes: list[str] = []
    runs: list[ScanRun] = []
    times: list[datetime] = []
    changed = unknown = False  # unknown: inputs that cannot be compared
    complete = True  # every connector has a scan time
    for connector, fp in fingerprints:
        if fp is None:
            reasons.append(f"{connector.name}: inputs cannot be fingerprinted")
            unknown = True
            complete = False
            continue
        if any_source:
            project = connector_project(connector)
            run = await graph.get_last_project_scan_run(connector.name, project)
            missing = f"project {project} never scanned" if project else "never scanned"
        else:
            run = await graph.get_last_scan_run(connector.name, fp.source)
            missing = f"never scanned from {fp.source}"
        if run is None:
            reasons.append(f"{connector.name}: {missing}")
            changed = True
            complete = False
            continue
        times.append(run.scanned_at)
        runs.append(run)
        if run.fingerprint != fp.digest:
            found, version_only = _differences(run, fp)
            lines = [f"{connector.name}: {d}" for d in found]
            if shared and version_only:
                notes.extend(lines)
            else:
                reasons.extend(lines)
                changed = True
    return Staleness(
        stale=True if changed else (None if unknown else False),
        scanned_at=min(times) if complete else None,
        reasons=reasons,
        notes=notes,
        # Validated again on read: the graph may hold values no scan wrote.
        commit=valid_commit(_shared_value([r.git_commit for r in runs])) if complete else None,
        branch=valid_branch(_shared_value([r.git_branch for r in runs])) if complete else None,
    )


def workspace_base_branch(ws: WorkspaceConfig) -> str | None:
    """The base branch .puxti.yml names, from its first configured connector;
    None when none is configured."""
    configured = ws.configured()
    return configured[0][1].base_branch if configured else None


def compare_base(status: Staleness, fingerprints: Fingerprints, base_branch: str | None) -> None:
    """Fill `status.base_branch` and `status.base_moved`: whether the branch a
    shared graph describes has moved past it in this checkout's last fetch.
    The branch is the one the graph was scanned from, else `base_branch` (the
    workspace's). Runs git, so call it off the event loop; never raises."""
    branch = valid_branch(status.branch or base_branch)
    if not status.commit or not branch:
        return
    path = next((git_paths(c, fp)[0] for c, fp in fingerprints if fp is not None), None)
    try:
        status.base_moved = base_moved(status.commit, branch, path)
    except Exception as exc:
        logger.warning("Cannot compare the graph's commit with origin/%s: %s", branch, exc)
        return
    status.base_branch = branch
