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
from puxti.core.graph import GraphStore
from puxti.models import SourceFingerprint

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
_PATH_CONFIG_KEYS = frozenset({"schema_path", "views_dir", "specs_dir", "manifest_path"})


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
    settings_key = json.dumps(
        {
            "config": _portable(connector.config),
            "puxti": __version__,
            "connectors": sorted(
                json.dumps([c.name, _portable(c.config)], sort_keys=True, default=str)
                for c in connectors
            ),
        },
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(f"{fp.digest}\0{settings_key}".encode()).hexdigest()
    return SourceFingerprint(source=fp.source, digest=digest)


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
    has none; False when all match; None when nothing proves a change but
    something could not be compared: no connector is configured, or a
    connector's inputs cannot be read.
    `scanned_at` is the oldest of each connector's last completed scan, the
    time the whole graph is at least as fresh as; None when any connector has
    no scan to compare with. `reasons` lists everything that is not known to
    match, which is what `scan --if-changed` rescans on."""

    stale: bool | None
    scanned_at: datetime | None
    reasons: list[str] = field(default_factory=list)


async def check_staleness(
    graph: GraphStore, fingerprints: Fingerprints, any_source: bool = False
) -> Staleness:
    """Compare each connector's current fingerprint with its last completed scan.
    An empty graph is always stale.

    By default a scan counts only when it read the same path (`scan
    --if-changed`). With `any_source`, the last scan of the connector's project
    from any checkout counts and only contents are compared: a shared graph
    scanned in CI, or another worktree's scan, still matches identical files."""
    if not await graph.has_entities():
        return Staleness(stale=True, scanned_at=None, reasons=["the Knowledge Graph is empty"])
    if not fingerprints:
        return Staleness(stale=None, scanned_at=None)
    reasons: list[str] = []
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
        if run.fingerprint != fp.digest:
            # The fingerprint also covers connector settings and the puxti
            # version, and a scan run does not record them apart (see #108).
            reasons.append(
                f"{connector.name}: changed since the last scan "
                "(files, connector settings or puxti version)"
            )
            changed = True
    return Staleness(
        stale=True if changed else (None if unknown else False),
        scanned_at=min(times) if complete else None,
        reasons=reasons,
    )
