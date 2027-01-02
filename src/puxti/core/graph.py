"""Knowledge Graph store.

Two interchangeable backends implement the same :class:`GraphStore` interface:
a SQLite one (:class:`SqliteKnowledgeGraph`, the default, a local file at
``~/.puxti/graph.db``) and a Postgres one
(:class:`~puxti.core.graph_postgres.PostgresKnowledgeGraph`, opt-in via
``DATABASE_URL``). Call sites construct a store through the :func:`KnowledgeGraph`
factory, which picks the backend at runtime.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import aiosqlite

from puxti.core.ingestion import is_ingestion_id
from puxti.models import (
    LEGACY_EDGE_PROVENANCE_MAP,
    LEGACY_PROVENANCE_MAP,
    ChangeEvent,
    CorrectionEvent,
    Definition,
    Edge,
    Entity,
    EntityStatus,
    EntityType,
    Provenance,
    ScanRun,
    SemanticEdge,
    normalize_provenance,
)
from puxti.settings import settings

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path.home() / ".puxti" / "graph.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    source_connector TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'bound',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entities_name_connector ON entities(name, source_connector);
CREATE INDEX IF NOT EXISTS idx_entities_project ON entities(project);

CREATE TABLE IF NOT EXISTS lineage_edges (
    from_id TEXT NOT NULL,
    to_id TEXT NOT NULL,
    connector TEXT NOT NULL,
    type TEXT NOT NULL,
    PRIMARY KEY (from_id, to_id, connector)
);
CREATE INDEX IF NOT EXISTS idx_lineage_to ON lineage_edges(to_id);

CREATE TABLE IF NOT EXISTS semantic_edges (
    from_id TEXT NOT NULL,
    to_id TEXT NOT NULL,
    type TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (from_id, to_id, type)
);
CREATE INDEX IF NOT EXISTS idx_semantic_to ON semantic_edges(to_id);

CREATE TABLE IF NOT EXISTS definitions (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    description TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    change_event_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_definitions_entity_version ON definitions(entity_id, version);

CREATE TABLE IF NOT EXISTS change_events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    source_entity_id TEXT NOT NULL,
    change TEXT NOT NULL,
    semantic_context TEXT NOT NULL DEFAULT '',
    declared_by TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    detected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS correction_events (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    old_definition_id TEXT NOT NULL,
    new_definition_id TEXT NOT NULL,
    classified_as TEXT NOT NULL,
    change_event_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id TEXT PRIMARY KEY,
    connector TEXT NOT NULL,
    source TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    inputs_digest TEXT,
    settings_digest TEXT,
    puxti_version TEXT,
    git_commit TEXT,
    git_branch TEXT
);
CREATE INDEX IF NOT EXISTS idx_scan_runs_source ON scan_runs(connector, source, scanned_at);
"""


# scan_runs columns added after the table shipped, all nullable. Both backends'
# _migrate add them to an existing graph; a read-only connection skips
# migrations, so its reads select NULL for any it finds missing.
SCAN_RUN_ADDED_COLUMNS = (
    "inputs_digest",
    "settings_digest",
    "puxti_version",
    "git_commit",
    "git_branch",
)
_SCAN_RUN_COLUMNS = ("id", "connector", "source", "project", "fingerprint", "scanned_at")


def scan_run_select(missing: set[str]) -> str:
    """SELECT over scan_runs for a ScanRun, with NULL for columns in `missing`.
    Column names come from the constants above, never from input."""
    added = (f"NULL AS {c}" if c in missing else c for c in SCAN_RUN_ADDED_COLUMNS)
    return f"SELECT {', '.join((*_SCAN_RUN_COLUMNS, *added))} FROM scan_runs"


def scan_run_insert(placeholders: list[str]) -> str:
    columns = (*_SCAN_RUN_COLUMNS, *SCAN_RUN_ADDED_COLUMNS)
    return f"INSERT INTO scan_runs ({', '.join(columns)}) VALUES ({', '.join(placeholders)})"


def scan_run_values(run: ScanRun) -> tuple:
    """Values for scan_run_insert, in its column order."""
    return (
        run.id,
        run.connector,
        run.source,
        run.project,
        run.fingerprint,
        run.scanned_at.isoformat(),
        run.inputs_digest,
        run.settings_digest,
        run.puxti_version,
        run.git_commit,
        run.git_branch,
    )


# Shared by both backends' purge_project ($1 is the project; SQLite swaps in ?).
# Runs recorded under the project go. So do project-less runs (Prisma, SQL
# views, Airflow name no project) of connectors that owned entities here, since
# their entity projects ("prisma", a view's schema) never match a run's.
_PURGE_SCAN_RUNS_SQL = (
    "DELETE FROM scan_runs WHERE project = $1 OR (project = '' AND connector IN "
    "(SELECT DISTINCT source_connector FROM entities WHERE project = $1))"
)


def _to_entity(row: aiosqlite.Row) -> Entity:
    return Entity(
        id=row["id"],
        name=row["name"],
        type=row["type"],
        source_connector=row["source_connector"],
        project=row["project"] or "",
        status=(row["status"] if "status" in row.keys() else "bound") or "bound",
    )


def _read_provenance(value: str, *, edge: bool = False) -> Provenance:
    try:
        return normalize_provenance(value, edge=edge)
    except ValueError:
        # Protect unknown definitions from being overwritten by a seed scan.
        logger.warning("Unknown stored provenance %r, treating as user_created", value)
        return Provenance.USER_CREATED


def _to_semantic_edge(row: aiosqlite.Row) -> SemanticEdge:
    return SemanticEdge(
        from_entity_id=row["from_id"],
        to_entity_id=row["to_id"],
        type=row["type"],
        description=row["description"] or "",
        created_by=_read_provenance(row["created_by"], edge=True),
    )


def _to_definition(row: aiosqlite.Row, prefix: str = "") -> Definition:
    """Map a definitions row to a Definition. `prefix` reads aliased columns from a
    join (``def_`` for ``d.id AS def_id`` and so on). Every reader goes through
    here so no field silently falls back to its model default."""
    return Definition(
        id=row[f"{prefix}id"],
        entity_id=row[f"{prefix}entity_id"],
        description=row[f"{prefix}description"],
        version=row[f"{prefix}version"],
        created_by=_read_provenance(row[f"{prefix}created_by"]),
        change_event_id=row[f"{prefix}change_event_id"],
        created_at=datetime.fromisoformat(row[f"{prefix}created_at"]),
    )


_SEARCH_SPLIT = re.compile(r"[\s_.\-]+")

# Words beyond this are ignored: each one adds a LIKE check per entity row.
_SEARCH_MAX_TERMS = 10

# Entity name with separators folded to spaces, so "average order" matches
# "average_order_value" and "Average-Order Value" alike.
_NORMALIZED_NAME = "REPLACE(REPLACE(REPLACE(LOWER(e.name), '_', ' '), '-', ' '), '.', ' ')"


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_sql(
    query: str,
    entity_type: EntityType | None,
    limit: int,
    placeholder: Callable[[int], str],
) -> tuple[str, list[object]] | None:
    """Build the entity search query shared by both backends, or None when the
    query has no searchable terms or `limit` is below 1. `placeholder(n)` renders the n-th (1-based)
    bind parameter in the backend's style, so ranking stays identical across
    SQLite and Postgres.

    Every term (up to _SEARCH_MAX_TERMS) must appear in the entity's name or
    ID. Rank: exact ID or name match, then name prefix, then all terms in the
    name, then ID-only matches. Ties prefer non-column entities, then shorter
    names. Entities are ranked and limited before the latest definition is
    joined, so the definition lookup runs only for the returned rows."""
    terms = [t for t in _SEARCH_SPLIT.split(query.strip().lower()) if t][:_SEARCH_MAX_TERMS]
    if not terms or limit < 1:
        return None

    params: list[object] = []

    def bind(value: object) -> str:
        params.append(value)
        return placeholder(len(params))

    phrase = " ".join(terms)
    exact = bind(query.strip().lower())
    exact_name = bind(phrase)
    prefix = bind(_like_escape(phrase) + "%")
    patterns = [bind(f"%{_like_escape(t)}%") for t in terms]

    in_name = " AND ".join(f"LOWER(e.name) LIKE {p} ESCAPE '\\'" for p in patterns)
    in_name_or_id = " AND ".join(
        f"(LOWER(e.name) LIKE {p} ESCAPE '\\' OR LOWER(e.id) LIKE {p} ESCAPE '\\')"
        for p in patterns
    )
    where = in_name_or_id
    if entity_type is not None:
        where += f" AND e.type = {bind(entity_type.value)}"

    sql = f"""
        SELECT m.*,
               d.id AS def_id, d.entity_id AS def_entity_id,
               d.description AS def_description, d.version AS def_version,
               d.created_by AS def_created_by, d.change_event_id AS def_change_event_id,
               d.created_at AS def_created_at
        FROM (
            SELECT e.*,
                   CASE
                       WHEN LOWER(e.id) = {exact} OR LOWER(e.name) = {exact}
                            OR {_NORMALIZED_NAME} = {exact_name} THEN 0
                       WHEN {_NORMALIZED_NAME} LIKE {prefix} ESCAPE '\\' THEN 1
                       WHEN {in_name} THEN 2
                       ELSE 3
                   END AS search_rank,
                   CASE WHEN e.type = '{EntityType.COLUMN.value}' THEN 1 ELSE 0 END
                       AS search_is_column
            FROM entities e
            WHERE {where}
            ORDER BY search_rank, search_is_column, LENGTH(e.name), e.id
            LIMIT {bind(limit)}
        ) m
        LEFT JOIN definitions d ON d.id = (
            SELECT id FROM definitions WHERE entity_id = m.id ORDER BY version DESC LIMIT 1
        )
        ORDER BY m.search_rank, m.search_is_column, LENGTH(m.name), m.id
    """
    return sql, params


def _to_entity_with_definition(row: aiosqlite.Row) -> tuple[Entity, Definition | None]:
    definition = _to_definition(row, prefix="def_") if row["def_id"] else None
    return _to_entity(row), definition


class GraphStore(Protocol):
    """Interface every Knowledge Graph backend implements.

    Both :class:`SqliteKnowledgeGraph` and
    :class:`~puxti.core.graph_postgres.PostgresKnowledgeGraph` satisfy this
    structurally. It exists for type annotations and to document the contract;
    the parametrized repository test suite (run against both backends) is what
    actually guards parity.
    """

    async def connect(self, read_only: bool = False) -> None: ...
    async def close(self) -> None: ...

    # Entities
    async def upsert_entity(self, entity: Entity) -> None: ...
    async def upsert_entity_by_name(self, entity: Entity) -> Entity: ...
    async def get_entity_by_name(self, name: str, connector: str) -> Entity | None: ...
    async def get_entity_by_id(self, entity_id: str) -> Entity | None: ...
    async def get_all_entity_ids(self) -> list[str]: ...
    async def get_connector_entity_ids(self, connector: str) -> list[str]: ...
    async def has_entities(self) -> bool: ...
    async def filter_existing_entity_ids(self, entity_ids: list[str]) -> list[str]: ...
    async def get_all_entities_with_definitions(
        self,
    ) -> list[tuple[Entity, Definition | None]]: ...
    async def search_entities(
        self, query: str, entity_type: EntityType | None = None, limit: int = 20
    ) -> list[tuple[Entity, Definition | None]]: ...

    # Proposed entities
    async def get_proposed_entities(self) -> list[Entity]: ...
    async def get_reconcile_candidates(self) -> list[Entity]: ...
    async def bind_entity(self, proposed_id: str, real_id: str) -> None: ...

    # Structural lineage edges
    async def upsert_edge(self, edge: Edge) -> None: ...
    async def replace_lineage(
        self,
        connector: str,
        from_ids: list[str],
        edges: list[Edge],
        read_connectors: set[str] | None = None,
    ) -> int: ...
    async def get_structural_dependents(self, entity_id: str) -> list[Entity]: ...
    async def get_structural_ancestors(self, entity_id: str) -> list[tuple[Entity, int]]: ...
    async def get_structural_dependents_with_depth(
        self, entity_id: str
    ) -> list[tuple[Entity, int]]: ...

    # Semantic graph
    async def upsert_semantic_edge(self, edge: SemanticEdge) -> None: ...
    async def get_all_semantic_edges(self) -> list[SemanticEdge]: ...
    async def get_all_lineage_edges(self) -> list[Edge]: ...
    async def get_entity_semantic_edges(self, entity_id: str) -> list[SemanticEdge]: ...
    async def get_semantic_dependents_with_depth(
        self, entity_id: str
    ) -> list[tuple[Entity, int]]: ...
    async def get_semantic_dependents(self, entity_id: str) -> list[Entity]: ...
    async def get_feeds_producers(self, entity_id: str) -> list[Entity]: ...
    async def delete_semantic_edge(self, from_entity_id: str, to_entity_id: str) -> None: ...

    # Definitions
    async def upsert_definition(self, definition: Definition) -> None: ...
    async def get_latest_definition(self, entity_id: str) -> Definition | None: ...
    async def get_definition_history(self, entity_id: str) -> list[Definition]: ...

    # Change and correction events
    async def save_change_event(self, event: ChangeEvent) -> None: ...
    async def write_correction(
        self, event: CorrectionEvent, updated_edges: list[SemanticEdge]
    ) -> None: ...

    # Project management
    # Scan runs
    async def record_scan_run(self, run: ScanRun) -> None: ...
    async def invalidate_scan_runs(self, connector: str, project: str) -> None: ...
    async def get_last_scan_fingerprint(self, connector: str, source: str) -> str | None: ...
    async def get_last_scan_run(self, connector: str, source: str) -> ScanRun | None: ...
    async def get_last_project_scan_run(self, connector: str, project: str) -> ScanRun | None: ...

    async def get_projects(self) -> list[str]: ...
    async def purge_project(self, project: str) -> int: ...
    async def purge_all(self) -> int: ...


# Ids per IN (...) query, well under SQLite's bound-parameter limit.
_IN_BATCH = 500

# Target of an edge whose reference no scanned connector owns (puxti.core.resolution).
UNRESOLVED_ID_PREFIX = "sqlref."

_UPSERT_EDGE = """
    INSERT INTO lineage_edges (from_id, to_id, connector, type)
    VALUES (?, ?, ?, ?)
    ON CONFLICT(from_id, to_id, connector) DO UPDATE SET type=excluded.type
"""


def is_stale_edge(
    edges: list[Edge], read_connectors: set[str] | None
) -> Callable[[str, str, str | None], bool]:
    """A test for stored edges (from, to, connector owning the target) that `edges`
    replaces: true when the edge is no longer among them.

    An edge can also be missing because its target's connector was not scanned, or
    found nothing: the reference is still in the file but resolves to nothing, or
    past the unread dbt source to the dlt table behind it. So when `read_connectors`
    is given, an entity with such a reference keeps its edges to entities of any
    connector that was not read."""
    current = {(e.from_entity_id, e.to_entity_id) for e in edges}
    unresolved = {
        e.from_entity_id
        for e in edges
        if e.to_entity_id.startswith(UNRESOLVED_ID_PREFIX)
        or (is_ingestion_id(e.to_entity_id) and not is_ingestion_id(e.from_entity_id))
    }

    def is_stale(from_id: str, to_id: str, target_connector: str | None) -> bool:
        if (from_id, to_id) in current:
            return False
        unread = (
            read_connectors is not None
            and target_connector is not None
            and target_connector not in read_connectors
        )
        return not (unread and from_id in unresolved)

    return is_stale


async def _name_fallback(graph: Any, entity_id: str) -> list[Entity]:
    """Dependents of the model an ID names. Column IDs put the model name
    second-to-last ("model.jaffle_shop.orders.amount" → "orders"); model IDs put
    it last ("model.jaffle_shop.orders" → "orders"). The column reading is tried
    first, then the model one. A dlt table names no model: a dbt model of the same
    name is unrelated, so it gets no fallback."""
    if is_ingestion_id(entity_id):
        return []
    parts = entity_id.split(".")
    candidates = ([parts[-2]] if len(parts) >= 2 else []) + [parts[-1]]
    for model_name in candidates:
        if model_name:
            found = await graph._dependents_of_model_named(model_name)
            if found:
                return found
    return []


async def _fallback_seeds(graph: Any, entity_id: str, direct: list[Entity]) -> list[Entity]:
    """What to add to an entity's direct dependents.

    A column always gets its model's dependents: dbt has no column-level lineage,
    so the column's own edges (from BI specs) never list the models that read it.
    The model is found by ID (the column ID minus its last part), so a same-named
    model in another project is not mixed in. An entity with no direct dependents
    whose parent is not in the graph falls back to the lookup by model name."""
    etype = await graph._entity_type(entity_id)
    is_column = etype == EntityType.COLUMN.value
    if direct and not is_column:
        return []
    parent = entity_id.rsplit(".", 1)[0]
    if (is_column or etype is None) and parent != entity_id and await graph._entity_type(parent):
        found = await graph._direct_dependents([parent])
    else:
        found = await _name_fallback(graph, entity_id)
    seen = {e.id for e in direct} | {entity_id}
    return [e for e in found if e.id not in seen]


async def _merged_dependents(graph: Any, entity_id: str) -> list[Entity]:
    direct = await graph._direct_dependents([entity_id])
    return direct + await _fallback_seeds(graph, entity_id, direct)


async def _walk_with_fallback(graph: Any, entity_id: str) -> list[tuple[Entity, int]]:
    """Breadth-first walk downstream, one query per level. A node is revisited
    only at a shorter distance, so cycles end and there is no depth cap."""
    best: dict[str, tuple[Entity, int]] = {}

    async def walk(frontier: list[str], depth: int) -> None:
        while frontier:
            depth += 1
            reached: list[str] = []
            for entity in await graph._direct_dependents(frontier):
                if entity.id == entity_id or (entity.id in best and best[entity.id][1] <= depth):
                    continue
                best[entity.id] = (entity, depth)
                reached.append(entity.id)
            frontier = reached

    await walk([entity_id], 0)
    direct = [e for e, depth in best.values() if depth == 1]
    seeds = [
        seed
        for seed in await _fallback_seeds(graph, entity_id, direct)
        if seed.id not in best or best[seed.id][1] > 1
    ]
    for seed in seeds:
        best[seed.id] = (seed, 1)
    await walk([seed.id for seed in seeds], 1)
    return sorted(best.values(), key=lambda pair: (pair[1], pair[0].name))


class SqliteKnowledgeGraph:
    """SQLite-backed Knowledge Graph. Drop-in replacement for the Neo4j implementation."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or DEFAULT_DB_PATH
        self._db: aiosqlite.Connection | None = None
        # Tables a read-only connection found missing; see connect(read_only=True).
        self._missing_tables: set[str] = set()
        # SCAN_RUN_ADDED_COLUMNS a read-only connection found missing.
        self._missing_scan_columns: set[str] = set()

    async def connect(self, read_only: bool = False) -> None:
        """Open the graph. `read_only=True` never creates the file, the schema
        or a migration: a missing file opens as an empty in-memory database,
        and has_entities / get_last_scan_run treat a missing table as
        empty. For checks that must write nothing (`scan --if-changed --dry-run`)."""
        if read_only:
            if str(self._db_path) != ":memory:" and self._db_path.exists():
                uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
                self._db = await aiosqlite.connect(uri, uri=True)
            else:
                self._db = await aiosqlite.connect(":memory:")
            self._db.row_factory = aiosqlite.Row
            async with self._db.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
                present = {row["name"] for row in await cur.fetchall()}
            self._missing_tables = {"entities", "scan_runs"} - present
            if "scan_runs" in present:
                async with self._db.execute("PRAGMA table_info(scan_runs)") as cur:
                    columns = {row["name"] for row in await cur.fetchall()}
                self._missing_scan_columns = set(SCAN_RUN_ADDED_COLUMNS) - columns
            return
        if str(self._db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self._db_path))
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._migrate()
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.commit()
        logger.info("Knowledge Graph connected: %s", self._db_path)

    async def _migrate(self) -> None:
        """Idempotent, forward-only schema migrations for graphs created by
        earlier versions. `_SCHEMA` uses CREATE TABLE IF NOT EXISTS, so a column
        added to an existing table must be applied here, not in `_SCHEMA`."""
        async with self._db.execute("PRAGMA table_info(entities)") as cur:
            columns = {row["name"] for row in await cur.fetchall()}
        if "status" not in columns:
            # Pre-existing rows are all scanned entities → bound.
            await self._db.execute(
                "ALTER TABLE entities ADD COLUMN status TEXT NOT NULL DEFAULT 'bound'"
            )
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_entities_status ON entities(status)")
        async with self._db.execute("PRAGMA table_info(scan_runs)") as cur:
            scan_columns = {row["name"] for row in await cur.fetchall()}
        for column in SCAN_RUN_ADDED_COLUMNS:
            if column not in scan_columns:
                # Older runs keep NULL: their parts and checkout were never recorded.
                await self._db.execute(f"ALTER TABLE scan_runs ADD COLUMN {column} TEXT")
        async with self._db.execute("PRAGMA user_version") as cur:
            version = (await cur.fetchone())[0]
        if version < 1:
            for old_val, new_val in LEGACY_PROVENANCE_MAP.items():
                await self._db.execute(
                    "UPDATE definitions SET created_by = ? WHERE created_by = ?",
                    (new_val.value, old_val),
                )
            for old_val, new_val in LEGACY_EDGE_PROVENANCE_MAP.items():
                await self._db.execute(
                    "UPDATE semantic_edges SET created_by = ? WHERE created_by = ?",
                    (new_val.value, old_val),
                )
            await self._db.execute("PRAGMA user_version = 1")
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    # ── Entities ──────────────────────────────────────────────────────────────

    async def upsert_entity(self, entity: Entity) -> None:
        await self._db.execute(
            """
            INSERT INTO entities
                (id, name, type, source_connector, project, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, type=excluded.type,
                source_connector=excluded.source_connector,
                project=excluded.project, status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (
                entity.id,
                entity.name,
                entity.type.value,
                entity.source_connector,
                entity.project,
                entity.status.value,
                entity.created_at.isoformat(),
                entity.updated_at.isoformat(),
            ),
        )
        await self._db.commit()

    async def upsert_entity_by_name(self, entity: Entity) -> Entity:
        """Create or update an entity keyed on (name, source_connector). Returns stored entity."""
        async with self._db.execute(
            "SELECT id FROM entities WHERE name=? AND source_connector=?",
            (entity.name, entity.source_connector),
        ) as cur:
            row = await cur.fetchone()

        if row:
            existing_id = row["id"]
            await self._db.execute(
                "UPDATE entities SET type=?, project=?, status=?, updated_at=? WHERE id=?",
                (
                    entity.type.value,
                    entity.project,
                    entity.status.value,
                    entity.updated_at.isoformat(),
                    existing_id,
                ),
            )
            await self._db.commit()
            return Entity(
                id=existing_id,
                name=entity.name,
                type=entity.type,
                source_connector=entity.source_connector,
                project=entity.project,
                status=entity.status,
            )

        await self._db.execute(
            """
            INSERT INTO entities
                (id, name, type, source_connector, project, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity.id,
                entity.name,
                entity.type.value,
                entity.source_connector,
                entity.project,
                entity.status.value,
                entity.created_at.isoformat(),
                entity.updated_at.isoformat(),
            ),
        )
        await self._db.commit()
        return entity

    async def get_entity_by_name(self, name: str, connector: str) -> Entity | None:
        async with self._db.execute(
            "SELECT * FROM entities WHERE name=? AND source_connector=?",
            (name, connector),
        ) as cur:
            row = await cur.fetchone()
        return _to_entity(row) if row else None

    async def get_entity_by_id(self, entity_id: str) -> Entity | None:
        async with self._db.execute("SELECT * FROM entities WHERE id=?", (entity_id,)) as cur:
            row = await cur.fetchone()
        return _to_entity(row) if row else None

    async def get_all_entity_ids(self) -> list[str]:
        async with self._db.execute("SELECT id FROM entities ORDER BY id") as cur:
            return [row["id"] for row in await cur.fetchall()]

    async def get_connector_entity_ids(self, connector: str) -> list[str]:
        """IDs of the entities a connector owns."""
        async with self._db.execute(
            "SELECT id FROM entities WHERE source_connector=? ORDER BY id", (connector,)
        ) as cur:
            return [row["id"] for row in await cur.fetchall()]

    async def has_entities(self) -> bool:
        if "entities" in self._missing_tables:
            return False
        async with self._db.execute("SELECT 1 FROM entities LIMIT 1") as cur:
            return await cur.fetchone() is not None

    async def filter_existing_entity_ids(self, entity_ids: list[str]) -> list[str]:
        if not entity_ids:
            return []
        placeholders = ",".join("?" * len(entity_ids))
        async with self._db.execute(
            f"SELECT id FROM entities WHERE id IN ({placeholders})", entity_ids
        ) as cur:
            return [row["id"] for row in await cur.fetchall()]

    async def get_all_entities_with_definitions(
        self,
    ) -> list[tuple[Entity, Definition | None]]:
        async with self._db.execute(
            """
            SELECT e.*,
                   d.id AS def_id, d.entity_id AS def_entity_id,
                   d.description AS def_description, d.version AS def_version,
                   d.created_by AS def_created_by, d.change_event_id AS def_change_event_id,
                   d.created_at AS def_created_at
            FROM entities e
            LEFT JOIN definitions d ON d.id = (
                SELECT id FROM definitions WHERE entity_id=e.id ORDER BY version DESC LIMIT 1
            )
            ORDER BY e.name
            """
        ) as cur:
            rows = await cur.fetchall()

        result = []
        for row in rows:
            entity = _to_entity(row)
            definition = None
            if row["def_id"]:
                definition = _to_definition(row, prefix="def_")
            result.append((entity, definition))
        return result

    async def search_entities(
        self, query: str, entity_type: EntityType | None = None, limit: int = 20
    ) -> list[tuple[Entity, Definition | None]]:
        """Entities whose name or ID matches every term of `query`, best match
        first, each with its latest definition. See :func:`_search_sql`."""
        built = _search_sql(query, entity_type, limit, lambda n: f"?{n}")
        if built is None:
            return []
        sql, params = built
        async with self._db.execute(sql, params) as cur:
            return [_to_entity_with_definition(r) for r in await cur.fetchall()]

    # ── Proposed entities ──────────────────────────────────────────────────────

    async def get_proposed_entities(self) -> list[Entity]:
        """Return entities defined ahead of code (status='proposed'), not yet bound."""
        async with self._db.execute(
            "SELECT * FROM entities WHERE status=? ORDER BY name",
            (EntityStatus.PROPOSED.value,),
        ) as cur:
            return [_to_entity(r) for r in await cur.fetchall()]

    async def get_reconcile_candidates(self) -> list[Entity]:
        """Bound model/view/table/metric entities a proposed metric could bind to."""
        types = (
            EntityType.MODEL.value,
            EntityType.VIEW.value,
            EntityType.TABLE.value,
            EntityType.METRIC.value,
        )
        placeholders = ",".join("?" * len(types))
        async with self._db.execute(
            f"SELECT * FROM entities WHERE status=? AND type IN ({placeholders})",
            (EntityStatus.BOUND.value, *types),
        ) as cur:
            return [_to_entity(r) for r in await cur.fetchall()]

    async def bind_entity(self, proposed_id: str, real_id: str) -> None:
        """Bind a proposed entity to a real one: carry its latest definition onto
        the real entity as a new version, re-point its semantic edges, then remove
        the placeholder. Safe on collisions (edges are de-duped, self-loops
        dropped)."""
        proposed_def = await self.get_latest_definition(proposed_id)
        if proposed_def is not None:
            existing = await self.get_latest_definition(real_id)
            new_def = Definition(
                entity_id=real_id,
                description=proposed_def.description,
                version=(existing.version + 1) if existing else 1,
                created_by=Provenance.USER_CREATED,
            )
            # Inline INSERT (no commit) rather than upsert_definition, which commits
            # mid-bind: the whole bind must be one transaction, or a later failure
            # leaves the target defined while the placeholder survives, and a retry
            # writes a duplicate version.
            await self._db.execute(
                """
                INSERT INTO definitions
                    (id, entity_id, description, version, created_by, change_event_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_def.id,
                    new_def.entity_id,
                    new_def.description,
                    new_def.version,
                    new_def.created_by,
                    new_def.change_event_id,
                    new_def.created_at.isoformat(),
                ),
            )

        # Re-point semantic edges from the placeholder onto the real entity,
        # dropping self-loops and de-duping against edges already on the target.
        async with self._db.execute(
            "SELECT from_id, to_id, type, description, created_by, created_at "
            "FROM semantic_edges WHERE from_id=? OR to_id=?",
            (proposed_id, proposed_id),
        ) as cur:
            edges = await cur.fetchall()
        for e in edges:
            new_from = real_id if e["from_id"] == proposed_id else e["from_id"]
            new_to = real_id if e["to_id"] == proposed_id else e["to_id"]
            if new_from == new_to:
                continue
            await self._db.execute(
                """
                INSERT INTO semantic_edges
                    (from_id, to_id, type, description, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(from_id, to_id, type) DO NOTHING
                """,
                (new_from, new_to, e["type"], e["description"], e["created_by"], e["created_at"]),
            )

        await self._db.execute(
            "DELETE FROM semantic_edges WHERE from_id=? OR to_id=?", (proposed_id, proposed_id)
        )
        await self._db.execute("DELETE FROM definitions WHERE entity_id=?", (proposed_id,))
        await self._db.execute("DELETE FROM entities WHERE id=?", (proposed_id,))
        await self._db.commit()

    # ── Structural lineage edges ───────────────────────────────────────────────

    async def upsert_edge(self, edge: Edge) -> None:
        await self._db.execute(
            _UPSERT_EDGE,
            (edge.from_entity_id, edge.to_entity_id, edge.connector, edge.type.value),
        )
        await self._db.commit()

    async def replace_lineage(
        self,
        connector: str,
        from_ids: list[str],
        edges: list[Edge],
        read_connectors: set[str] | None = None,
    ) -> int:
        """Make `edges` the only lineage `connector` has from any of `from_ids`, in
        one transaction. Edges another connector wrote, or from other entities, stay.
        With `read_connectors`, so do edges whose target nobody read (see
        is_stale_edge). Returns how many edges were removed."""
        is_stale = is_stale_edge(edges, read_connectors)
        try:
            stale: list[tuple[str, str, str]] = []
            for i in range(0, len(from_ids), _IN_BATCH):
                chunk = from_ids[i : i + _IN_BATCH]
                placeholders = ",".join("?" * len(chunk))
                async with self._db.execute(
                    "SELECT le.from_id, le.to_id, e.source_connector FROM lineage_edges le "
                    "LEFT JOIN entities e ON e.id = le.to_id "
                    f"WHERE le.connector=? AND le.from_id IN ({placeholders})",
                    (connector, *chunk),
                ) as cur:
                    stale += [
                        (row["from_id"], row["to_id"], connector)
                        for row in await cur.fetchall()
                        if is_stale(row["from_id"], row["to_id"], row["source_connector"])
                    ]
            await self._db.executemany(
                "DELETE FROM lineage_edges WHERE from_id=? AND to_id=? AND connector=?", stale
            )
            await self._db.executemany(
                _UPSERT_EDGE,
                [(e.from_entity_id, e.to_entity_id, connector, e.type.value) for e in edges],
            )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise
        return len(stale)

    async def get_structural_dependents(self, entity_id: str) -> list[Entity]:
        """Return direct structural dependents (single-hop LINEAGE). Falls back to name lookup.

        For a column, dependents of its model (found by name) are always included:
        dbt has no column-level lineage, so the column's own edges (from BI specs)
        never list the downstream models that read it."""
        return await _merged_dependents(self, entity_id)

    async def get_structural_dependents_with_depth(
        self, entity_id: str
    ) -> list[tuple[Entity, int]]:
        """Every entity downstream through lineage, with its shortest hop depth.

        Walks DEPENDS_ON edges against their direction (a dashboard depends on a
        chart, which depends on a model), so a model's charts and dashboards are
        reached too. Where get_structural_dependents adds a column's model
        dependents or falls back to the name lookup, the walk continues from each
        entity found. There is no depth cap; cycles end the walk."""
        return await _walk_with_fallback(self, entity_id)

    # Primitives for the module-level helpers shared with the Postgres backend.

    async def _direct_dependents(self, ids: list[str]) -> list[Entity]:
        """Distinct entities with a lineage edge to any of ids."""
        found: dict[str, Entity] = {}
        for i in range(0, len(ids), _IN_BATCH):
            chunk = ids[i : i + _IN_BATCH]
            placeholders = ",".join("?" * len(chunk))
            async with self._db.execute(
                f"""
                SELECT DISTINCT e.* FROM lineage_edges le
                JOIN entities e ON e.id = le.from_id
                WHERE le.to_id IN ({placeholders})
                """,
                chunk,
            ) as cur:
                for row in await cur.fetchall():
                    found[row["id"]] = _to_entity(row)
        return list(found.values())

    async def _dependents_of_model_named(self, model_name: str) -> list[Entity]:
        async with self._db.execute(
            """
            SELECT DISTINCT e.* FROM lineage_edges le
            JOIN entities e ON e.id = le.from_id
            JOIN entities src ON src.id = le.to_id
            WHERE src.name=? AND src.type='model'
            """,
            (model_name,),
        ) as cur:
            return [_to_entity(r) for r in await cur.fetchall()]

    async def _entity_type(self, entity_id: str) -> str | None:
        async with self._db.execute("SELECT type FROM entities WHERE id=?", (entity_id,)) as cur:
            row = await cur.fetchone()
        return row["type"] if row else None

    async def get_structural_ancestors(self, entity_id: str) -> list[tuple[Entity, int]]:
        """Return upstream model ancestors with hop depth via recursive CTE."""
        async with self._db.execute(
            """
            WITH RECURSIVE ancs(id, depth) AS (
                SELECT to_id, 1 FROM lineage_edges WHERE from_id=?
                UNION ALL
                SELECT le.to_id, ancs.depth + 1
                FROM lineage_edges le JOIN ancs ON le.from_id = ancs.id
                WHERE ancs.depth < 20
            )
            SELECT e.*, MIN(ancs.depth) AS depth
            FROM ancs JOIN entities e ON e.id = ancs.id
            WHERE e.type = 'model'
            GROUP BY ancs.id
            ORDER BY MIN(ancs.depth)
            """,
            (entity_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [(_to_entity(r), r["depth"]) for r in rows]

    # ── Semantic graph ────────────────────────────────────────────────────────

    async def upsert_semantic_edge(self, edge: SemanticEdge) -> None:
        await self._db.execute(
            """
            INSERT INTO semantic_edges (from_id, to_id, type, description, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_id, to_id, type) DO UPDATE SET
                description=excluded.description,
                created_by=excluded.created_by,
                created_at=excluded.created_at
            """,
            (
                edge.from_entity_id,
                edge.to_entity_id,
                edge.type.value,
                edge.description,
                edge.created_by,
                edge.created_at.isoformat(),
            ),
        )
        await self._db.commit()

    async def get_all_semantic_edges(self) -> list[SemanticEdge]:
        async with self._db.execute(
            """
            SELECT se.from_id, se.to_id, se.type, se.description, se.created_by, se.created_at
            FROM semantic_edges se
            JOIN entities a ON a.id = se.from_id
            JOIN entities b ON b.id = se.to_id
            ORDER BY a.name, b.name
            """
        ) as cur:
            rows = await cur.fetchall()
        return [_to_semantic_edge(r) for r in rows]

    async def get_all_lineage_edges(self) -> list[Edge]:
        """All structural lineage edges whose endpoints are real entities (dangling
        `sqlref.` placeholder targets are excluded via the joins)."""
        async with self._db.execute(
            """
            SELECT le.from_id, le.to_id, le.connector, le.type
            FROM lineage_edges le
            JOIN entities a ON a.id = le.from_id
            JOIN entities b ON b.id = le.to_id
            ORDER BY a.name, b.name
            """
        ) as cur:
            rows = await cur.fetchall()
        return [
            Edge(
                from_entity_id=r["from_id"],
                to_entity_id=r["to_id"],
                type=r["type"],
                connector=r["connector"],
            )
            for r in rows
        ]

    async def get_entity_semantic_edges(self, entity_id: str) -> list[SemanticEdge]:
        async with self._db.execute(
            """
            SELECT from_id, to_id, type, description, created_by, created_at
            FROM semantic_edges WHERE from_id=? OR to_id=?
            """,
            (entity_id, entity_id),
        ) as cur:
            rows = await cur.fetchall()
        return [_to_semantic_edge(r) for r in rows]

    async def get_semantic_dependents_with_depth(self, entity_id: str) -> list[tuple[Entity, int]]:
        """Return entities with SEMANTIC paths pointing to entity_id, with min hop depth."""
        async with self._db.execute(
            """
            WITH RECURSIVE deps(id, depth) AS (
                SELECT from_id, 1 FROM semantic_edges WHERE to_id=?
                UNION ALL
                SELECT se.from_id, deps.depth + 1
                FROM semantic_edges se JOIN deps ON se.to_id = deps.id
                WHERE deps.depth < 10
            )
            SELECT e.*, MIN(deps.depth) AS depth
            FROM deps JOIN entities e ON e.id = deps.id
            GROUP BY deps.id
            ORDER BY MIN(deps.depth)
            """,
            (entity_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [(_to_entity(r), r["depth"]) for r in rows]

    async def get_semantic_dependents(self, entity_id: str) -> list[Entity]:
        async with self._db.execute(
            """
            WITH RECURSIVE deps(id) AS (
                SELECT from_id FROM semantic_edges WHERE to_id=?
                UNION
                SELECT se.from_id FROM semantic_edges se JOIN deps ON se.to_id = deps.id
            )
            SELECT DISTINCT e.* FROM deps JOIN entities e ON e.id = deps.id
            """,
            (entity_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_to_entity(r) for r in rows]

    async def get_feeds_producers(self, entity_id: str) -> list[Entity]:
        ids_to_check = [entity_id]
        if "." in entity_id:
            parent_id = entity_id.rsplit(".", 1)[0]
            if parent_id != entity_id:
                ids_to_check.append(parent_id)

        placeholders = ",".join("?" * len(ids_to_check))
        seen: set[str] = set()
        entities: list[Entity] = []
        async with self._db.execute(
            f"""
            SELECT DISTINCT e.* FROM semantic_edges se
            JOIN entities e ON e.id = se.from_id
            WHERE se.to_id IN ({placeholders}) AND se.type='feeds'
            """,
            ids_to_check,
        ) as cur:
            for row in await cur.fetchall():
                if row["id"] not in seen:
                    seen.add(row["id"])
                    entities.append(_to_entity(row))
        return entities

    async def delete_semantic_edge(self, from_entity_id: str, to_entity_id: str) -> None:
        await self._db.execute(
            "DELETE FROM semantic_edges WHERE from_id=? AND to_id=?",
            (from_entity_id, to_entity_id),
        )
        await self._db.commit()

    # ── Definitions ───────────────────────────────────────────────────────────

    async def upsert_definition(self, definition: Definition) -> None:
        await self._db.execute(
            """
            INSERT INTO definitions
                (id, entity_id, description, version, created_by, change_event_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                description=excluded.description,
                version=excluded.version,
                created_by=excluded.created_by
            """,
            (
                definition.id,
                definition.entity_id,
                definition.description,
                definition.version,
                definition.created_by,
                definition.change_event_id,
                definition.created_at.isoformat(),
            ),
        )
        await self._db.commit()

    async def get_latest_definition(self, entity_id: str) -> Definition | None:
        async with self._db.execute(
            "SELECT * FROM definitions WHERE entity_id=? ORDER BY version DESC LIMIT 1",
            (entity_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        return _to_definition(row)

    async def get_definition_history(self, entity_id: str) -> list[Definition]:
        """Return all definition versions for an entity, oldest first."""
        async with self._db.execute(
            "SELECT * FROM definitions WHERE entity_id=? ORDER BY version ASC",
            (entity_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_to_definition(row) for row in rows]

    # ── Change and correction events ──────────────────────────────────────────

    async def save_change_event(self, event: ChangeEvent) -> None:
        await self._db.execute(
            """
            INSERT INTO change_events
                (id, type, source_entity_id, change, semantic_context,
                 declared_by, status, detected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status=excluded.status,
                semantic_context=excluded.semantic_context
            """,
            (
                event.id,
                event.type.value,
                event.source_entity_id,
                json.dumps(event.change),
                event.semantic_context or "",
                event.declared_by or "",
                event.status.value,
                event.detected_at.isoformat(),
            ),
        )
        await self._db.commit()

    async def write_correction(
        self, event: CorrectionEvent, updated_edges: list[SemanticEdge]
    ) -> None:
        for from_id, to_id in event.edges_removed:
            await self._db.execute(
                "DELETE FROM semantic_edges WHERE from_id=? AND to_id=?",
                (from_id, to_id),
            )

        for edge in updated_edges:
            await self._db.execute(
                """
                INSERT INTO semantic_edges
                    (from_id, to_id, type, description, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(from_id, to_id, type) DO UPDATE SET
                    description=excluded.description,
                    created_by=excluded.created_by,
                    created_at=excluded.created_at
                """,
                (
                    edge.from_entity_id,
                    edge.to_entity_id,
                    edge.type.value,
                    edge.description,
                    edge.created_by,
                    edge.created_at.isoformat(),
                ),
            )

        await self._db.execute(
            """
            INSERT INTO correction_events
                (id, entity_id, old_definition_id, new_definition_id,
                 classified_as, change_event_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.entity_id,
                event.old_definition_id,
                event.new_definition_id,
                event.classified_as,
                event.change_event_id,
                event.created_at.isoformat(),
            ),
        )
        await self._db.commit()

    # ── Scan runs ─────────────────────────────────────────────────────────────

    async def record_scan_run(self, run: ScanRun) -> None:
        # Another checkout of the same project writes the same entity IDs, so a
        # scan from here makes every other source's run stale.
        await self._db.execute(
            "DELETE FROM scan_runs WHERE connector=? AND project=? AND source != ?",
            (run.connector, run.project, run.source),
        )
        await self._db.execute(
            scan_run_insert(["?"] * len(scan_run_values(run))), scan_run_values(run)
        )
        await self._db.commit()

    async def invalidate_scan_runs(self, connector: str, project: str) -> None:
        """Drop every run of `connector` for `project`, from any source. Called
        before a scan writes, so a scan that fails or comes back incomplete
        leaves no run (here or in another checkout) that --if-changed trusts."""
        await self._db.execute(
            "DELETE FROM scan_runs WHERE connector=? AND project=?", (connector, project)
        )
        await self._db.commit()

    async def get_last_scan_fingerprint(self, connector: str, source: str) -> str | None:
        run = await self.get_last_scan_run(connector, source)
        return run.fingerprint if run else None

    async def get_last_scan_run(self, connector: str, source: str) -> ScanRun | None:
        if "scan_runs" in self._missing_tables:
            return None
        async with self._db.execute(
            f"{scan_run_select(self._missing_scan_columns)} "
            "WHERE connector=? AND source=? ORDER BY scanned_at DESC LIMIT 1",
            (connector, source),
        ) as cur:
            row = await cur.fetchone()
        return ScanRun(**dict(row)) if row else None

    async def get_last_project_scan_run(self, connector: str, project: str) -> ScanRun | None:
        """The latest run of `connector` for `project`, from whichever checkout
        scanned it. For staleness, which compares contents, not paths."""
        if "scan_runs" in self._missing_tables:
            return None
        async with self._db.execute(
            f"{scan_run_select(self._missing_scan_columns)} "
            "WHERE connector=? AND project=? ORDER BY scanned_at DESC LIMIT 1",
            (connector, project),
        ) as cur:
            row = await cur.fetchone()
        return ScanRun(**dict(row)) if row else None

    # ── Project management ────────────────────────────────────────────────────

    async def get_projects(self) -> list[str]:
        async with self._db.execute(
            "SELECT DISTINCT project FROM entities "
            "WHERE project IS NOT NULL AND project != '' ORDER BY project"
        ) as cur:
            return [row["project"] for row in await cur.fetchall()]

    async def purge_project(self, project: str) -> int:
        # A purged project must rescan (see _PURGE_SCAN_RUNS_SQL).
        await self._db.execute(_PURGE_SCAN_RUNS_SQL.replace("$1", "?"), (project, project))
        async with self._db.execute("SELECT id FROM entities WHERE project=?", (project,)) as cur:
            ids = [row["id"] for row in await cur.fetchall()]

        count = len(ids)
        if ids:
            ph = ",".join("?" * len(ids))
            await self._db.execute(f"DELETE FROM definitions WHERE entity_id IN ({ph})", ids)
            await self._db.execute(
                f"DELETE FROM semantic_edges WHERE from_id IN ({ph}) OR to_id IN ({ph})",
                ids + ids,
            )
            await self._db.execute(
                f"DELETE FROM lineage_edges WHERE from_id IN ({ph}) OR to_id IN ({ph})",
                ids + ids,
            )
            # Audit records referencing the purged entities go too — matching
            # purge_all, which wipes both event tables.
            await self._db.execute(
                f"DELETE FROM change_events WHERE source_entity_id IN ({ph})", ids
            )
            await self._db.execute(f"DELETE FROM correction_events WHERE entity_id IN ({ph})", ids)
            await self._db.execute("DELETE FROM entities WHERE project=?", (project,))
        await self._db.commit()
        return count

    async def purge_all(self) -> int:
        async with self._db.execute("SELECT COUNT(*) AS n FROM entities") as cur:
            row = await cur.fetchone()
        count = row["n"] if row else 0

        for table in (
            "correction_events",
            "change_events",
            "definitions",
            "semantic_edges",
            "lineage_edges",
            "entities",
            "scan_runs",
        ):
            await self._db.execute(f"DELETE FROM {table}")
        await self._db.commit()
        return count


def KnowledgeGraph(db_path: Path | None = None) -> GraphStore:
    """Construct the Knowledge Graph store for this environment.

    - An explicit ``db_path`` always selects SQLite (used by tests and any caller
      that wants a specific file or ``:memory:``).
    - Otherwise, if ``DATABASE_URL`` names a Postgres DSN
      (``postgres://`` / ``postgresql://``), the Postgres backend is used.
    - Otherwise SQLite at the default location (``~/.puxti/graph.db``).

    Kept as a callable named ``KnowledgeGraph`` so existing call sites
    (``KnowledgeGraph()`` then ``await .connect()``) and their test mocks are
    unchanged across backends.
    """
    if db_path is not None:
        return SqliteKnowledgeGraph(db_path)

    url = settings.database_url.strip()
    if url.startswith(("postgres://", "postgresql://")):
        # Imported lazily so the optional asyncpg dependency and this module are
        # only loaded when the Postgres backend is actually selected.
        from puxti.core.graph_postgres import PostgresKnowledgeGraph

        return PostgresKnowledgeGraph(url)

    return SqliteKnowledgeGraph()
