"""Postgres-backed Knowledge Graph.

An opt-in alternative to the default SQLite store, selected when ``DATABASE_URL``
names a Postgres DSN (see :func:`puxti.core.graph.KnowledgeGraph`). It implements
the same :class:`~puxti.core.graph.GraphStore` interface and reuses the SQLite
schema and row readers verbatim, so the two backends stay behaviourally
identical — the parametrized repository test suite runs against both.

Requires the ``asyncpg`` driver (``pip install 'puxti[postgres]'``), imported
lazily in :meth:`PostgresKnowledgeGraph.connect` so it is only needed when this
backend is actually used.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging

from puxti.core.graph import (
    _PURGE_SCAN_RUNS_SQL,
    _SCHEMA,
    SCAN_RUN_ADDED_COLUMNS,
    _merged_dependents,
    _search_sql,
    _to_definition,
    _to_entity,
    _to_entity_with_definition,
    _to_semantic_edge,
    _walk_with_fallback,
    is_stale_edge,
    scan_run_insert,
    scan_run_select,
    scan_run_values,
)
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
)

logger = logging.getLogger(__name__)

_PROVENANCE_MIGRATION = "provenance_enum"
# Arbitrary fixed key for pg_advisory_xact_lock; advisory locks are database-wide.
_MIGRATION_LOCK_KEY = 0x70757874
_LINEAGE_LOCK_KEY = 0x70757874696C  # any other fixed key


_UPSERT_EDGE = """
    INSERT INTO lineage_edges (from_id, to_id, connector, type)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (from_id, to_id, connector) DO UPDATE SET type = EXCLUDED.type
"""


def _serialized(method):
    """Serialize a public backend operation on the shared asyncpg connection.

    The MCP server reuses one `PostgresKnowledgeGraph` (and its single
    connection) across tool handlers that the MCP SDK may run concurrently.
    asyncpg forbids overlapping operations on one connection, so each public
    method holds a per-instance lock across all of its statements — including a
    full transaction — before touching the connection. The lock is not
    reentrant, so a serialized method must never call another serialized method
    on the same instance; nested reads use the unlocked `_*` helpers instead.
    """

    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with self._lock:
            return await method(self, *args, **kwargs)

    return wrapper


class PostgresKnowledgeGraph:
    """Postgres-backed Knowledge Graph (implements ``GraphStore``).

    Timestamps are stored as ISO-8601 ``TEXT`` and the schema is identical to the
    SQLite backend, so stored values round-trip the same way through both. A
    single connection mirrors the SQLite single-connection model; the
    multi-statement operations are wrapped in a transaction for atomicity.
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn = None  # asyncpg.Connection, set in connect()
        # Serializes operations on the single shared connection (see _serialized).
        self._lock = asyncio.Lock()
        # Tables a read-only connection found missing; see connect(read_only=True).
        self._missing_tables: set[str] = set()
        # SCAN_RUN_ADDED_COLUMNS a read-only connection found missing.
        self._missing_scan_columns: set[str] = set()

    @_serialized
    async def connect(self, read_only: bool = False) -> None:
        """Open the graph. `read_only=True` skips the schema and migrations
        and makes the session read-only, so a role without write access can
        run it; has_entities / get_last_scan_run treat a missing table
        as empty."""
        try:
            import asyncpg
        except ModuleNotFoundError as exc:  # pragma: no cover - import guard
            raise RuntimeError(
                "The Postgres backend requires the 'asyncpg' driver. Install it with:\n"
                "    pip install 'puxti[postgres]'"
            ) from exc

        self._conn = await asyncpg.connect(self._dsn)
        if read_only:
            try:
                await self._conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                self._missing_tables = {
                    t
                    for t in ("entities", "scan_runs")
                    if await self._conn.fetchval("SELECT to_regclass($1)", t) is None
                }
                if "scan_runs" not in self._missing_tables:
                    rows = await self._conn.fetch(
                        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass($1) "
                        "AND attnum > 0 AND NOT attisdropped",
                        "scan_runs",
                    )
                    columns = {row["attname"] for row in rows}
                    self._missing_scan_columns = set(SCAN_RUN_ADDED_COLUMNS) - columns
            except BaseException:
                self._conn.terminate()
                self._conn = None
                raise
            return
        try:
            # _SCHEMA is CREATE TABLE/INDEX IF NOT EXISTS and parameter-free, so
            # it runs as a single multi-statement execute.
            await self._conn.execute(_SCHEMA)
            await self._migrate()
        except BaseException:
            # Schema setup failed or was cancelled (e.g. a health-check timeout)
            # after the socket opened. Terminate the connection and reset _conn so
            # the Postgres session isn't leaked and a later connect() retries
            # cleanly. terminate() is synchronous, so it still runs while a
            # cancellation is unwinding.
            self._conn.terminate()
            self._conn = None
            raise
        # No DSN in the log line — it may carry a password.
        logger.info("Knowledge Graph connected: postgres")

    async def _migrate(self) -> None:
        """Idempotent, forward-only migrations for graphs created by earlier
        versions. ``_SCHEMA`` uses CREATE TABLE IF NOT EXISTS, so a column added
        to an existing table must be applied here, not in the schema."""
        await self._conn.execute(
            "ALTER TABLE entities ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'bound'"
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entities_status ON entities(status)"
        )
        for column in SCAN_RUN_ADDED_COLUMNS:
            # Older runs keep NULL: their parts and checkout were never recorded.
            await self._conn.execute(
                f"ALTER TABLE scan_runs ADD COLUMN IF NOT EXISTS {column} TEXT"
            )
        # Postgres has no PRAGMA user_version: a marker row makes one-time data
        # migrations run once per graph instead of on every write connect.
        # One transaction, so a failure never records the marker without the data.
        async with self._conn.transaction():
            # Concurrent first connects after an upgrade would otherwise race on
            # CREATE TABLE IF NOT EXISTS (a pg_type unique violation) and on the
            # marker check. The lock is released at commit; a waiter then sees
            # the committed marker and skips.
            await self._conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK_KEY)
            await self._conn.execute(
                "CREATE TABLE IF NOT EXISTS puxti_migrations (name TEXT PRIMARY KEY)"
            )
            applied = await self._conn.fetchval(
                "SELECT 1 FROM puxti_migrations WHERE name = $1", _PROVENANCE_MIGRATION
            )
            if applied is None:
                for old_val, new_val in LEGACY_PROVENANCE_MAP.items():
                    await self._conn.execute(
                        "UPDATE definitions SET created_by = $1 WHERE created_by = $2",
                        new_val.value,
                        old_val,
                    )
                for old_val, new_val in LEGACY_EDGE_PROVENANCE_MAP.items():
                    await self._conn.execute(
                        "UPDATE semantic_edges SET created_by = $1 WHERE created_by = $2",
                        new_val.value,
                        old_val,
                    )
                await self._conn.execute(
                    "INSERT INTO puxti_migrations (name) VALUES ($1)", _PROVENANCE_MIGRATION
                )

    @_serialized
    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ── Entities ──────────────────────────────────────────────────────────────

    @_serialized
    async def upsert_entity(self, entity: Entity) -> None:
        await self._conn.execute(
            """
            INSERT INTO entities
                (id, name, type, source_connector, project, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name, type = EXCLUDED.type,
                source_connector = EXCLUDED.source_connector,
                project = EXCLUDED.project, status = EXCLUDED.status,
                updated_at = EXCLUDED.updated_at
            """,
            entity.id,
            entity.name,
            entity.type.value,
            entity.source_connector,
            entity.project,
            entity.status.value,
            entity.created_at.isoformat(),
            entity.updated_at.isoformat(),
        )

    @_serialized
    async def upsert_entity_by_name(self, entity: Entity) -> Entity:
        """Create or update an entity keyed on (name, source_connector). Returns stored entity."""
        row = await self._conn.fetchrow(
            "SELECT id FROM entities WHERE name = $1 AND source_connector = $2",
            entity.name,
            entity.source_connector,
        )

        if row:
            existing_id = row["id"]
            await self._conn.execute(
                "UPDATE entities SET type = $1, project = $2, status = $3, updated_at = $4 "
                "WHERE id = $5",
                entity.type.value,
                entity.project,
                entity.status.value,
                entity.updated_at.isoformat(),
                existing_id,
            )
            return Entity(
                id=existing_id,
                name=entity.name,
                type=entity.type,
                source_connector=entity.source_connector,
                project=entity.project,
                status=entity.status,
            )

        await self._conn.execute(
            """
            INSERT INTO entities
                (id, name, type, source_connector, project, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            entity.id,
            entity.name,
            entity.type.value,
            entity.source_connector,
            entity.project,
            entity.status.value,
            entity.created_at.isoformat(),
            entity.updated_at.isoformat(),
        )
        return entity

    @_serialized
    async def get_entity_by_name(self, name: str, connector: str) -> Entity | None:
        row = await self._conn.fetchrow(
            "SELECT * FROM entities WHERE name = $1 AND source_connector = $2",
            name,
            connector,
        )
        return _to_entity(row) if row else None

    @_serialized
    async def get_entity_by_id(self, entity_id: str) -> Entity | None:
        row = await self._conn.fetchrow("SELECT * FROM entities WHERE id = $1", entity_id)
        return _to_entity(row) if row else None

    @_serialized
    async def get_all_entity_ids(self) -> list[str]:
        rows = await self._conn.fetch("SELECT id FROM entities ORDER BY id")
        return [row["id"] for row in rows]

    @_serialized
    async def get_connector_entity_ids(self, connector: str) -> list[str]:
        """IDs of the entities a connector owns."""
        rows = await self._conn.fetch(
            "SELECT id FROM entities WHERE source_connector = $1 ORDER BY id", connector
        )
        return [row["id"] for row in rows]

    @_serialized
    async def has_entities(self) -> bool:
        if "entities" in self._missing_tables:
            return False
        return await self._conn.fetchval("SELECT 1 FROM entities LIMIT 1") is not None

    @_serialized
    async def filter_existing_entity_ids(self, entity_ids: list[str]) -> list[str]:
        if not entity_ids:
            return []
        rows = await self._conn.fetch(
            "SELECT id FROM entities WHERE id = ANY($1::text[])", entity_ids
        )
        return [row["id"] for row in rows]

    @_serialized
    async def get_all_entities_with_definitions(
        self,
    ) -> list[tuple[Entity, Definition | None]]:
        rows = await self._conn.fetch(
            """
            SELECT e.*,
                   d.id AS def_id, d.entity_id AS def_entity_id,
                   d.description AS def_description, d.version AS def_version,
                   d.created_by AS def_created_by, d.change_event_id AS def_change_event_id,
                   d.created_at AS def_created_at
            FROM entities e
            LEFT JOIN definitions d ON d.id = (
                SELECT id FROM definitions WHERE entity_id = e.id ORDER BY version DESC LIMIT 1
            )
            ORDER BY e.name
            """
        )

        result = []
        for row in rows:
            entity = _to_entity(row)
            definition = None
            if row["def_id"]:
                definition = _to_definition(row, prefix="def_")
            result.append((entity, definition))
        return result

    @_serialized
    async def search_entities(
        self, query: str, entity_type: EntityType | None = None, limit: int = 20
    ) -> list[tuple[Entity, Definition | None]]:
        """Entities whose name or ID matches every term of `query`, best match
        first, each with its latest definition. See :func:`~puxti.core.graph._search_sql`."""
        built = _search_sql(query, entity_type, limit, lambda n: f"${n}")
        if built is None:
            return []
        sql, params = built
        rows = await self._conn.fetch(sql, *params)
        return [_to_entity_with_definition(r) for r in rows]

    # ── Proposed entities ──────────────────────────────────────────────────────

    @_serialized
    async def get_proposed_entities(self) -> list[Entity]:
        """Return entities defined ahead of code (status='proposed'), not yet bound."""
        rows = await self._conn.fetch(
            "SELECT * FROM entities WHERE status = $1 ORDER BY name",
            EntityStatus.PROPOSED.value,
        )
        return [_to_entity(r) for r in rows]

    @_serialized
    async def get_reconcile_candidates(self) -> list[Entity]:
        """Bound model/view/table/metric entities a proposed metric could bind to."""
        types = [
            EntityType.MODEL.value,
            EntityType.VIEW.value,
            EntityType.TABLE.value,
            EntityType.METRIC.value,
        ]
        rows = await self._conn.fetch(
            "SELECT * FROM entities WHERE status = $1 AND type = ANY($2::text[])",
            EntityStatus.BOUND.value,
            types,
        )
        return [_to_entity(r) for r in rows]

    @_serialized
    async def bind_entity(self, proposed_id: str, real_id: str) -> None:
        """Bind a proposed entity to a real one: carry its latest definition onto
        the real entity as a new version, re-point its semantic edges, then remove
        the placeholder. The whole bind runs in one transaction so a mid-way
        failure can't leave the target defined while the placeholder survives."""
        async with self._conn.transaction():
            proposed_def = await self._latest_definition_unlocked(proposed_id)
            if proposed_def is not None:
                existing = await self._latest_definition_unlocked(real_id)
                new_def = Definition(
                    entity_id=real_id,
                    description=proposed_def.description,
                    version=(existing.version + 1) if existing else 1,
                    created_by=Provenance.USER_CREATED,
                )
                await self._conn.execute(
                    """
                    INSERT INTO definitions
                        (id, entity_id, description, version,
                         created_by, change_event_id, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    new_def.id,
                    new_def.entity_id,
                    new_def.description,
                    new_def.version,
                    new_def.created_by,
                    new_def.change_event_id,
                    new_def.created_at.isoformat(),
                )

            # Re-point semantic edges from the placeholder onto the real entity,
            # dropping self-loops and de-duping against edges already on the target.
            edges = await self._conn.fetch(
                "SELECT from_id, to_id, type, description, created_by, created_at "
                "FROM semantic_edges WHERE from_id = $1 OR to_id = $1",
                proposed_id,
            )
            for e in edges:
                new_from = real_id if e["from_id"] == proposed_id else e["from_id"]
                new_to = real_id if e["to_id"] == proposed_id else e["to_id"]
                if new_from == new_to:
                    continue
                await self._conn.execute(
                    """
                    INSERT INTO semantic_edges
                        (from_id, to_id, type, description, created_by, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (from_id, to_id, type) DO NOTHING
                    """,
                    new_from,
                    new_to,
                    e["type"],
                    e["description"],
                    e["created_by"],
                    e["created_at"],
                )

            await self._conn.execute(
                "DELETE FROM semantic_edges WHERE from_id = $1 OR to_id = $1", proposed_id
            )
            await self._conn.execute("DELETE FROM definitions WHERE entity_id = $1", proposed_id)
            await self._conn.execute("DELETE FROM entities WHERE id = $1", proposed_id)

    # ── Structural lineage edges ───────────────────────────────────────────────

    @_serialized
    async def upsert_edge(self, edge: Edge) -> None:
        await self._conn.execute(
            _UPSERT_EDGE,
            edge.from_entity_id,
            edge.to_entity_id,
            edge.connector,
            edge.type.value,
        )

    @_serialized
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
        async with self._conn.transaction():
            # Scans running at once (two CI jobs) would lock the same rows in
            # different orders and deadlock; the second waits instead.
            await self._conn.execute("SELECT pg_advisory_xact_lock($1)", _LINEAGE_LOCK_KEY)
            rows = await self._conn.fetch(
                "SELECT le.from_id, le.to_id, e.source_connector FROM lineage_edges le "
                "LEFT JOIN entities e ON e.id = le.to_id "
                "WHERE le.connector = $1 AND le.from_id = ANY($2::text[])",
                connector,
                from_ids,
            )
            stale = [
                (row["from_id"], row["to_id"], connector)
                for row in rows
                if is_stale(row["from_id"], row["to_id"], row["source_connector"])
            ]
            await self._conn.executemany(
                "DELETE FROM lineage_edges WHERE from_id = $1 AND to_id = $2 AND connector = $3",
                stale,
            )
            await self._conn.executemany(
                _UPSERT_EDGE,
                [(e.from_entity_id, e.to_entity_id, connector, e.type.value) for e in edges],
            )
        return len(stale)

    @_serialized
    async def get_structural_dependents(self, entity_id: str) -> list[Entity]:
        """Return direct structural dependents (single-hop LINEAGE). Falls back to name lookup.
        See SqliteKnowledgeGraph.get_structural_dependents."""
        return await _merged_dependents(self, entity_id)

    @_serialized
    async def get_structural_dependents_with_depth(
        self, entity_id: str
    ) -> list[tuple[Entity, int]]:
        """Every entity downstream through lineage, with its shortest hop depth.
        See SqliteKnowledgeGraph.get_structural_dependents_with_depth."""
        return await _walk_with_fallback(self, entity_id)

    # Unlocked primitives for the shared helpers; only serialized methods call them.

    async def _direct_dependents(self, ids: list[str]) -> list[Entity]:
        """Distinct entities with a lineage edge to any of ids."""
        rows = await self._conn.fetch(
            """
            SELECT DISTINCT e.* FROM lineage_edges le
            JOIN entities e ON e.id = le.from_id
            WHERE le.to_id = ANY($1::text[])
            """,
            ids,
        )
        return [_to_entity(r) for r in rows]

    async def _dependents_of_model_named(self, model_name: str) -> list[Entity]:
        rows = await self._conn.fetch(
            """
            SELECT DISTINCT e.* FROM lineage_edges le
            JOIN entities e ON e.id = le.from_id
            JOIN entities src ON src.id = le.to_id
            WHERE src.name = $1 AND src.type = 'model'
            """,
            model_name,
        )
        return [_to_entity(r) for r in rows]

    async def _entity_type(self, entity_id: str) -> str | None:
        return await self._conn.fetchval("SELECT type FROM entities WHERE id = $1", entity_id)

    @_serialized
    async def get_structural_ancestors(self, entity_id: str) -> list[tuple[Entity, int]]:
        """Return upstream model ancestors with hop depth via recursive CTE."""
        # GROUP BY the entity primary key: Postgres then allows selecting the
        # other e.* columns (functionally dependent on the PK) alongside MIN().
        rows = await self._conn.fetch(
            """
            WITH RECURSIVE ancs(id, depth) AS (
                SELECT to_id, 1 FROM lineage_edges WHERE from_id = $1
                UNION ALL
                SELECT le.to_id, ancs.depth + 1
                FROM lineage_edges le JOIN ancs ON le.from_id = ancs.id
                WHERE ancs.depth < 20
            )
            SELECT e.*, MIN(ancs.depth) AS depth
            FROM ancs JOIN entities e ON e.id = ancs.id
            WHERE e.type = 'model'
            GROUP BY e.id
            ORDER BY MIN(ancs.depth)
            """,
            entity_id,
        )
        return [(_to_entity(r), r["depth"]) for r in rows]

    # ── Semantic graph ────────────────────────────────────────────────────────

    @_serialized
    async def upsert_semantic_edge(self, edge: SemanticEdge) -> None:
        await self._conn.execute(
            """
            INSERT INTO semantic_edges (from_id, to_id, type, description, created_by, created_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (from_id, to_id, type) DO UPDATE SET
                description = EXCLUDED.description,
                created_by = EXCLUDED.created_by,
                created_at = EXCLUDED.created_at
            """,
            edge.from_entity_id,
            edge.to_entity_id,
            edge.type.value,
            edge.description,
            edge.created_by,
            edge.created_at.isoformat(),
        )

    @_serialized
    async def get_all_semantic_edges(self) -> list[SemanticEdge]:
        rows = await self._conn.fetch(
            """
            SELECT se.from_id, se.to_id, se.type, se.description, se.created_by, se.created_at
            FROM semantic_edges se
            JOIN entities a ON a.id = se.from_id
            JOIN entities b ON b.id = se.to_id
            ORDER BY a.name, b.name
            """
        )
        return [_to_semantic_edge(r) for r in rows]

    @_serialized
    async def get_all_lineage_edges(self) -> list[Edge]:
        """All structural lineage edges whose endpoints are real entities (dangling
        `sqlref.` placeholder targets are excluded via the joins)."""
        rows = await self._conn.fetch(
            """
            SELECT le.from_id, le.to_id, le.connector, le.type
            FROM lineage_edges le
            JOIN entities a ON a.id = le.from_id
            JOIN entities b ON b.id = le.to_id
            ORDER BY a.name, b.name
            """
        )
        return [
            Edge(
                from_entity_id=r["from_id"],
                to_entity_id=r["to_id"],
                type=r["type"],
                connector=r["connector"],
            )
            for r in rows
        ]

    @_serialized
    async def get_entity_semantic_edges(self, entity_id: str) -> list[SemanticEdge]:
        rows = await self._conn.fetch(
            """
            SELECT from_id, to_id, type, description, created_by, created_at
            FROM semantic_edges WHERE from_id = $1 OR to_id = $1
            """,
            entity_id,
        )
        return [_to_semantic_edge(r) for r in rows]

    @_serialized
    async def get_semantic_dependents_with_depth(self, entity_id: str) -> list[tuple[Entity, int]]:
        """Return entities with SEMANTIC paths pointing to entity_id, with min hop depth."""
        rows = await self._conn.fetch(
            """
            WITH RECURSIVE deps(id, depth) AS (
                SELECT from_id, 1 FROM semantic_edges WHERE to_id = $1
                UNION ALL
                SELECT se.from_id, deps.depth + 1
                FROM semantic_edges se JOIN deps ON se.to_id = deps.id
                WHERE deps.depth < 10
            )
            SELECT e.*, MIN(deps.depth) AS depth
            FROM deps JOIN entities e ON e.id = deps.id
            GROUP BY e.id
            ORDER BY MIN(deps.depth)
            """,
            entity_id,
        )
        return [(_to_entity(r), r["depth"]) for r in rows]

    @_serialized
    async def get_semantic_dependents(self, entity_id: str) -> list[Entity]:
        rows = await self._conn.fetch(
            """
            WITH RECURSIVE deps(id) AS (
                SELECT from_id FROM semantic_edges WHERE to_id = $1
                UNION
                SELECT se.from_id FROM semantic_edges se JOIN deps ON se.to_id = deps.id
            )
            SELECT DISTINCT e.* FROM deps JOIN entities e ON e.id = deps.id
            """,
            entity_id,
        )
        return [_to_entity(r) for r in rows]

    @_serialized
    async def get_feeds_producers(self, entity_id: str) -> list[Entity]:
        ids_to_check = [entity_id]
        if "." in entity_id:
            parent_id = entity_id.rsplit(".", 1)[0]
            if parent_id != entity_id:
                ids_to_check.append(parent_id)

        seen: set[str] = set()
        entities: list[Entity] = []
        rows = await self._conn.fetch(
            """
            SELECT DISTINCT e.* FROM semantic_edges se
            JOIN entities e ON e.id = se.from_id
            WHERE se.to_id = ANY($1::text[]) AND se.type = 'feeds'
            """,
            ids_to_check,
        )
        for row in rows:
            if row["id"] not in seen:
                seen.add(row["id"])
                entities.append(_to_entity(row))
        return entities

    @_serialized
    async def delete_semantic_edge(self, from_entity_id: str, to_entity_id: str) -> None:
        await self._conn.execute(
            "DELETE FROM semantic_edges WHERE from_id = $1 AND to_id = $2",
            from_entity_id,
            to_entity_id,
        )

    # ── Definitions ───────────────────────────────────────────────────────────

    @_serialized
    async def upsert_definition(self, definition: Definition) -> None:
        await self._conn.execute(
            """
            INSERT INTO definitions
                (id, entity_id, description, version, created_by, change_event_id, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (id) DO UPDATE SET
                description = EXCLUDED.description,
                version = EXCLUDED.version,
                created_by = EXCLUDED.created_by
            """,
            definition.id,
            definition.entity_id,
            definition.description,
            definition.version,
            definition.created_by,
            definition.change_event_id,
            definition.created_at.isoformat(),
        )

    @_serialized
    async def get_latest_definition(self, entity_id: str) -> Definition | None:
        return await self._latest_definition_unlocked(entity_id)

    async def _latest_definition_unlocked(self, entity_id: str) -> Definition | None:
        """Body of get_latest_definition without the serialization lock, for
        callers that already hold it (bind_entity, inside its transaction)."""
        row = await self._conn.fetchrow(
            "SELECT * FROM definitions WHERE entity_id = $1 ORDER BY version DESC LIMIT 1",
            entity_id,
        )
        if not row:
            return None
        return _to_definition(row)

    @_serialized
    async def get_definition_history(self, entity_id: str) -> list[Definition]:
        """Return all definition versions for an entity, oldest first."""
        rows = await self._conn.fetch(
            "SELECT * FROM definitions WHERE entity_id = $1 ORDER BY version ASC",
            entity_id,
        )
        return [_to_definition(row) for row in rows]

    # ── Change and correction events ──────────────────────────────────────────

    @_serialized
    async def save_change_event(self, event: ChangeEvent) -> None:
        await self._conn.execute(
            """
            INSERT INTO change_events
                (id, type, source_entity_id, change, semantic_context,
                 declared_by, status, detected_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (id) DO UPDATE SET
                status = EXCLUDED.status,
                semantic_context = EXCLUDED.semantic_context
            """,
            event.id,
            event.type.value,
            event.source_entity_id,
            json.dumps(event.change),
            event.semantic_context or "",
            event.declared_by or "",
            event.status.value,
            event.detected_at.isoformat(),
        )

    @_serialized
    async def write_correction(
        self, event: CorrectionEvent, updated_edges: list[SemanticEdge]
    ) -> None:
        async with self._conn.transaction():
            for from_id, to_id in event.edges_removed:
                await self._conn.execute(
                    "DELETE FROM semantic_edges WHERE from_id = $1 AND to_id = $2",
                    from_id,
                    to_id,
                )

            for edge in updated_edges:
                await self._conn.execute(
                    """
                    INSERT INTO semantic_edges
                        (from_id, to_id, type, description, created_by, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (from_id, to_id, type) DO UPDATE SET
                        description = EXCLUDED.description,
                        created_by = EXCLUDED.created_by,
                        created_at = EXCLUDED.created_at
                    """,
                    edge.from_entity_id,
                    edge.to_entity_id,
                    edge.type.value,
                    edge.description,
                    edge.created_by,
                    edge.created_at.isoformat(),
                )

            await self._conn.execute(
                """
                INSERT INTO correction_events
                    (id, entity_id, old_definition_id, new_definition_id,
                     classified_as, change_event_id, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                event.id,
                event.entity_id,
                event.old_definition_id,
                event.new_definition_id,
                event.classified_as,
                event.change_event_id,
                event.created_at.isoformat(),
            )

    # ── Project management ────────────────────────────────────────────────────

    @_serialized
    async def get_projects(self) -> list[str]:
        rows = await self._conn.fetch(
            "SELECT DISTINCT project FROM entities "
            "WHERE project IS NOT NULL AND project != '' ORDER BY project"
        )
        return [row["project"] for row in rows]

    # ── Scan runs ─────────────────────────────────────────────────────────────

    @_serialized
    async def record_scan_run(self, run: ScanRun) -> None:
        async with self._conn.transaction():
            # See SqliteKnowledgeGraph.record_scan_run.
            await self._conn.execute(
                "DELETE FROM scan_runs WHERE connector = $1 AND project = $2 AND source != $3",
                run.connector,
                run.project,
                run.source,
            )
            values = scan_run_values(run)
            await self._conn.execute(
                scan_run_insert([f"${i}" for i in range(1, len(values) + 1)]), *values
            )

    @_serialized
    async def invalidate_scan_runs(self, connector: str, project: str) -> None:
        # See SqliteKnowledgeGraph.invalidate_scan_runs.
        await self._conn.execute(
            "DELETE FROM scan_runs WHERE connector = $1 AND project = $2", connector, project
        )

    async def get_last_scan_fingerprint(self, connector: str, source: str) -> str | None:
        # Not @_serialized itself: get_last_scan_run takes the lock.
        run = await self.get_last_scan_run(connector, source)
        return run.fingerprint if run else None

    @_serialized
    async def get_last_scan_run(self, connector: str, source: str) -> ScanRun | None:
        if "scan_runs" in self._missing_tables:
            return None
        row = await self._conn.fetchrow(
            f"{scan_run_select(self._missing_scan_columns)} "
            "WHERE connector = $1 AND source = $2 ORDER BY scanned_at DESC LIMIT 1",
            connector,
            source,
        )
        return ScanRun(**dict(row)) if row else None

    @_serialized
    async def get_last_project_scan_run(self, connector: str, project: str) -> ScanRun | None:
        # See SqliteKnowledgeGraph.get_last_project_scan_run.
        if "scan_runs" in self._missing_tables:
            return None
        row = await self._conn.fetchrow(
            f"{scan_run_select(self._missing_scan_columns)} "
            "WHERE connector = $1 AND project = $2 ORDER BY scanned_at DESC LIMIT 1",
            connector,
            project,
        )
        return ScanRun(**dict(row)) if row else None

    @_serialized
    async def purge_project(self, project: str) -> int:
        async with self._conn.transaction():
            # A purged project must rescan; see SqliteKnowledgeGraph.purge_project.
            await self._conn.execute(_PURGE_SCAN_RUNS_SQL, project)
            rows = await self._conn.fetch("SELECT id FROM entities WHERE project = $1", project)
            ids = [row["id"] for row in rows]

            if ids:
                await self._conn.execute(
                    "DELETE FROM definitions WHERE entity_id = ANY($1::text[])", ids
                )
                await self._conn.execute(
                    "DELETE FROM semantic_edges "
                    "WHERE from_id = ANY($1::text[]) OR to_id = ANY($1::text[])",
                    ids,
                )
                await self._conn.execute(
                    "DELETE FROM lineage_edges "
                    "WHERE from_id = ANY($1::text[]) OR to_id = ANY($1::text[])",
                    ids,
                )
                # Audit records referencing the purged entities go too — matching
                # purge_all, which wipes both event tables.
                await self._conn.execute(
                    "DELETE FROM change_events WHERE source_entity_id = ANY($1::text[])", ids
                )
                await self._conn.execute(
                    "DELETE FROM correction_events WHERE entity_id = ANY($1::text[])", ids
                )
                await self._conn.execute("DELETE FROM entities WHERE project = $1", project)
        return len(ids)

    @_serialized
    async def purge_all(self) -> int:
        async with self._conn.transaction():
            row = await self._conn.fetchrow("SELECT COUNT(*) AS n FROM entities")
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
                await self._conn.execute(f"DELETE FROM {table}")
        return count
