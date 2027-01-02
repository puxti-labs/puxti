"""Integration tests for the KnowledgeGraph backends.

The `kg` fixture is parametrized over both backends, so every test that uses it
runs against SQLite (in-memory) and — when TEST_DATABASE_URL is set — Postgres.
This shared suite is the parity guard between the two backends. The handful of
backend-specific tests (SQLite migration, SQLite single-commit) either manage
their own graph or guard on the backend type.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import aiosqlite
import pytest

from puxti.core.graph import GraphStore, KnowledgeGraph, SqliteKnowledgeGraph
from puxti.core.graph_postgres import PostgresKnowledgeGraph
from puxti.models import (
    ChangeEvent,
    ChangeType,
    Definition,
    Edge,
    EdgeType,
    Entity,
    EntityStatus,
    EntityType,
    ScanRun,
    SemanticEdge,
)


def _with_search_path(dsn: str, schema: str) -> str:
    """Return `dsn` with a libpq `options` parameter pinning the connection's
    search_path to `schema`, so the backend's CREATE TABLE statements land in an
    isolated schema we can drop afterwards — never touching existing tables."""
    parts = urlsplit(dsn)
    query = dict(parse_qsl(parts.query))
    query["options"] = f"-c search_path={schema}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


@pytest.fixture(params=["sqlite", "postgres"])
async def kg(request) -> GraphStore:
    if request.param == "postgres":
        # Opt-in, against a disposable test database. Each test gets a fresh
        # schema (dropped on teardown), so parametrized runs never collide and
        # any existing data in the target database is left untouched.
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set; skipping Postgres backend tests")

        import asyncpg

        schema = f"puxti_test_{uuid4().hex}"
        admin = await asyncpg.connect(url)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        graph = PostgresKnowledgeGraph(_with_search_path(url, schema))
        await graph.connect()
        try:
            yield graph
        finally:
            await graph.close()
            admin = await asyncpg.connect(url)
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()
    else:
        graph = KnowledgeGraph(db_path=Path(":memory:"))
        await graph.connect()
        try:
            yield graph
        finally:
            await graph.close()


def _entity(name: str, etype: EntityType = EntityType.MODEL, project: str = "test") -> Entity:
    return Entity(name=name, type=etype, source_connector="dbt", project=project)


def _sedge(from_id: str, to_id: str, etype: EdgeType = EdgeType.DERIVED_FROM) -> SemanticEdge:
    return SemanticEdge(
        from_entity_id=from_id,
        to_entity_id=to_id,
        type=etype,
        description="test edge",
        created_by="user_created",
    )


# ── entity CRUD ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upsert_and_get_entity_by_id(kg: KnowledgeGraph) -> None:
    e = _entity("orders")
    await kg.upsert_entity(e)
    result = await kg.get_entity_by_id(e.id)
    assert result is not None
    assert result.name == "orders"
    assert result.id == e.id


@pytest.mark.asyncio
async def test_get_entity_by_id_missing_returns_none(kg: KnowledgeGraph) -> None:
    assert await kg.get_entity_by_id("does-not-exist") is None


@pytest.mark.asyncio
async def test_upsert_entity_is_idempotent(kg: KnowledgeGraph) -> None:
    e = _entity("orders")
    await kg.upsert_entity(e)
    await kg.upsert_entity(e)
    ids = await kg.get_all_entity_ids()
    assert ids.count(e.id) == 1


@pytest.mark.asyncio
async def test_upsert_entity_by_name_creates_then_returns_same_id(kg: KnowledgeGraph) -> None:
    e = _entity("revenue")
    first = await kg.upsert_entity_by_name(e)
    second = await kg.upsert_entity_by_name(_entity("revenue"))
    assert first.id == second.id


@pytest.mark.asyncio
async def test_get_entity_by_name(kg: KnowledgeGraph) -> None:
    e = _entity("customers")
    await kg.upsert_entity(e)
    result = await kg.get_entity_by_name("customers", "dbt")
    assert result is not None
    assert result.id == e.id


@pytest.mark.asyncio
async def test_filter_existing_entity_ids(kg: KnowledgeGraph) -> None:
    e = _entity("orders")
    await kg.upsert_entity(e)
    found = await kg.filter_existing_entity_ids([e.id, "phantom-id"])
    assert e.id in found
    assert "phantom-id" not in found


@pytest.mark.asyncio
async def test_filter_existing_entity_ids_empty_input(kg: KnowledgeGraph) -> None:
    assert await kg.filter_existing_entity_ids([]) == []


# ── lineage edges ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upsert_edge_and_get_structural_dependents(kg: KnowledgeGraph) -> None:
    parent = await kg.upsert_entity_by_name(_entity("raw_orders"))
    child = await kg.upsert_entity_by_name(_entity("stg_orders"))
    await kg.upsert_edge(Edge(
        from_entity_id=child.id,
        to_entity_id=parent.id,
        type=EdgeType.DEPENDS_ON,
        connector="dbt",
    ))
    deps = await kg.get_structural_dependents(parent.id)
    assert any(e.id == child.id for e in deps)


@pytest.mark.asyncio
async def test_get_structural_ancestors(kg: KnowledgeGraph) -> None:
    source = await kg.upsert_entity_by_name(_entity("raw_orders"))
    stg = await kg.upsert_entity_by_name(_entity("stg_orders"))
    mart = await kg.upsert_entity_by_name(_entity("orders"))
    await kg.upsert_edge(
        Edge(
            from_entity_id=stg.id, to_entity_id=source.id,
            type=EdgeType.DEPENDS_ON, connector="dbt",
        )
    )
    await kg.upsert_edge(
        Edge(from_entity_id=mart.id, to_entity_id=stg.id, type=EdgeType.DEPENDS_ON, connector="dbt")
    )
    ancestors = await kg.get_structural_ancestors(mart.id)
    ancestor_ids = {e.id for e, _ in ancestors}
    assert stg.id in ancestor_ids
    assert source.id in ancestor_ids


# ── semantic edges ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upsert_and_get_semantic_edge(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("revenue"))
    b = await kg.upsert_entity_by_name(_entity("sales"))
    await kg.upsert_semantic_edge(_sedge(a.id, b.id))
    edges = await kg.get_all_semantic_edges()
    assert any(e.from_entity_id == a.id and e.to_entity_id == b.id for e in edges)


@pytest.mark.asyncio
async def test_delete_semantic_edge(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("a"))
    b = await kg.upsert_entity_by_name(_entity("b"))
    await kg.upsert_semantic_edge(_sedge(a.id, b.id))
    await kg.delete_semantic_edge(a.id, b.id)
    edges = await kg.get_all_semantic_edges()
    assert not any(e.from_entity_id == a.id for e in edges)


@pytest.mark.asyncio
async def test_get_semantic_dependents_with_depth(kg: KnowledgeGraph) -> None:
    # chain: c → b → a  (c and b depend on a transitively)
    a = await kg.upsert_entity_by_name(_entity("a"))
    b = await kg.upsert_entity_by_name(_entity("b"))
    c = await kg.upsert_entity_by_name(_entity("c"))
    await kg.upsert_semantic_edge(_sedge(b.id, a.id))
    await kg.upsert_semantic_edge(_sedge(c.id, b.id))
    deps = await kg.get_semantic_dependents_with_depth(a.id)
    depths = {e.id: d for e, d in deps}
    assert depths[b.id] == 1
    assert depths[c.id] == 2


@pytest.mark.asyncio
async def test_get_semantic_dependents(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("a"))
    b = await kg.upsert_entity_by_name(_entity("b"))
    await kg.upsert_semantic_edge(_sedge(b.id, a.id))
    deps = await kg.get_semantic_dependents(a.id)
    assert any(e.id == b.id for e in deps)


@pytest.mark.asyncio
async def test_get_entity_semantic_edges(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("a"))
    b = await kg.upsert_entity_by_name(_entity("b"))
    await kg.upsert_semantic_edge(_sedge(a.id, b.id))
    edges = await kg.get_entity_semantic_edges(a.id)
    assert len(edges) == 1
    assert edges[0].from_entity_id == a.id


# ── definitions ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upsert_and_get_latest_definition(kg: KnowledgeGraph) -> None:
    e = await kg.upsert_entity_by_name(_entity("orders"))
    d1 = Definition(entity_id=e.id, description="first", version=1, created_by="user_created")
    d2 = Definition(entity_id=e.id, description="second", version=2, created_by="user_created")
    await kg.upsert_definition(d1)
    await kg.upsert_definition(d2)
    latest = await kg.get_latest_definition(e.id)
    assert latest is not None
    assert latest.version == 2
    assert latest.description == "second"


@pytest.mark.asyncio
async def test_get_latest_definition_preserves_created_at(kg: KnowledgeGraph) -> None:
    # The stored timestamp must round-trip; a missing read falls back to "now",
    # which makes every definition look freshly authored in provenance output.
    e = await kg.upsert_entity_by_name(_entity("orders"))
    written_at = datetime(2025, 3, 14, 9, 30, tzinfo=UTC)
    await kg.upsert_definition(
        Definition(
            entity_id=e.id, description="first", version=1, created_by="user", created_at=written_at
        )
    )
    latest = await kg.get_latest_definition(e.id)
    assert latest is not None
    assert latest.created_at == written_at


@pytest.mark.asyncio
async def test_get_latest_definition_missing_returns_none(kg: KnowledgeGraph) -> None:
    assert await kg.get_latest_definition("no-entity") is None


@pytest.mark.asyncio
async def test_get_definition_history_returns_versions_in_order(kg: KnowledgeGraph) -> None:
    e = await kg.upsert_entity_by_name(_entity("orders"))
    d1 = Definition(entity_id=e.id, description="first", version=1, created_by="llm_inferred")
    d2 = Definition(entity_id=e.id, description="second", version=2, created_by="user")
    d3 = Definition(entity_id=e.id, description="third", version=3, created_by="user")
    for d in [d1, d2, d3]:
        await kg.upsert_definition(d)
    history = await kg.get_definition_history(e.id)
    assert len(history) == 3
    assert [h.version for h in history] == [1, 2, 3]
    assert history[0].description == "first"
    assert history[2].created_by == "user_created"


@pytest.mark.asyncio
async def test_get_definition_history_empty(kg: KnowledgeGraph) -> None:
    assert await kg.get_definition_history("no-entity") == []


# ── project management ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_projects(kg: KnowledgeGraph) -> None:
    await kg.upsert_entity_by_name(_entity("orders", project="alpha"))
    await kg.upsert_entity_by_name(_entity("revenue", project="beta"))
    projects = await kg.get_projects()
    assert "alpha" in projects
    assert "beta" in projects


@pytest.mark.asyncio
async def test_purge_project_removes_entities_and_edges(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("a", project="alpha"))
    b = await kg.upsert_entity_by_name(_entity("b", project="beta"))
    await kg.upsert_semantic_edge(_sedge(a.id, b.id))
    deleted = await kg.purge_project("alpha")
    assert deleted == 1
    assert await kg.get_entity_by_id(a.id) is None
    assert await kg.get_entity_by_id(b.id) is not None
    edges = await kg.get_all_semantic_edges()
    assert not any(e.from_entity_id == a.id for e in edges)


@pytest.mark.asyncio
async def test_purge_all(kg: KnowledgeGraph) -> None:
    await kg.upsert_entity_by_name(_entity("x"))
    await kg.upsert_entity_by_name(_entity("y"))
    deleted = await kg.purge_all()
    assert deleted == 2
    assert await kg.get_all_entity_ids() == []


# ── Scan runs ────────────────────────────────────────────────────────────────

def _run(fp: str, project: str = "alpha", source: str = "/p/manifest.json", at: int = 1) -> ScanRun:
    return ScanRun(
        connector="dbt", source=source, project=project, fingerprint=fp,
        scanned_at=datetime(2026, 1, 1, 0, 0, at, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_last_scan_fingerprint_is_none_before_any_run(kg: KnowledgeGraph) -> None:
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None


@pytest.mark.asyncio
async def test_last_scan_fingerprint_returns_latest_run_for_source(kg: KnowledgeGraph) -> None:
    await kg.record_scan_run(_run("old", at=1))
    await kg.record_scan_run(_run("new", at=2))
    await kg.record_scan_run(_run("other", project="beta", source="/q/manifest.json", at=3))
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") == "new"
    assert await kg.get_last_scan_fingerprint("prisma", "/p/manifest.json") is None


@pytest.mark.asyncio
async def test_last_scan_run_returns_the_whole_latest_run(kg: KnowledgeGraph) -> None:
    assert await kg.get_last_scan_run("dbt", "/p/manifest.json") is None
    await kg.record_scan_run(_run("old", at=1))
    await kg.record_scan_run(_run("new", at=2))
    run = await kg.get_last_scan_run("dbt", "/p/manifest.json")
    assert run is not None
    assert (run.connector, run.source, run.project, run.fingerprint) == (
        "dbt", "/p/manifest.json", "alpha", "new",
    )
    assert run.scanned_at == datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC)


@pytest.mark.asyncio
async def test_last_project_scan_run_ignores_the_source(kg: KnowledgeGraph) -> None:
    assert await kg.get_last_project_scan_run("dbt", "alpha") is None
    await kg.record_scan_run(_run("a", source="/checkout-a/manifest.json", at=1))
    await kg.record_scan_run(_run("b", source="/checkout-b/manifest.json", at=2))
    await kg.record_scan_run(_run("q", project="beta", source="/q/manifest.json", at=3))
    run = await kg.get_last_project_scan_run("dbt", "alpha")
    assert run is not None
    assert (run.source, run.fingerprint) == ("/checkout-b/manifest.json", "b")
    assert await kg.get_last_project_scan_run("prisma", "alpha") is None


@pytest.mark.asyncio
async def test_scan_from_another_checkout_invalidates_the_first(kg: KnowledgeGraph) -> None:
    # Two checkouts of one project write the same entity IDs, so the first
    # checkout's run no longer describes the graph.
    await kg.record_scan_run(_run("a", source="/checkout-a/manifest.json", at=1))
    await kg.record_scan_run(_run("b", source="/checkout-b/manifest.json", at=2))
    assert await kg.get_last_scan_fingerprint("dbt", "/checkout-a/manifest.json") is None
    assert await kg.get_last_scan_fingerprint("dbt", "/checkout-b/manifest.json") == "b"


@pytest.mark.asyncio
async def test_invalidate_scan_runs_drops_only_that_project(kg: KnowledgeGraph) -> None:
    await kg.record_scan_run(_run("p"))
    await kg.record_scan_run(_run("q", project="beta", source="/q/manifest.json"))
    await kg.invalidate_scan_runs("dbt", "alpha")
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None
    assert await kg.get_last_scan_fingerprint("dbt", "/q/manifest.json") == "q"


@pytest.mark.asyncio
async def test_purge_project_clears_its_scan_runs(kg: KnowledgeGraph) -> None:
    # No entities in "alpha": its scan runs still go, or --if-changed would skip
    # a rescan of a purged project.
    await kg.record_scan_run(_run("a", project="alpha"))
    await kg.record_scan_run(_run("b", project="beta", source="/q/manifest.json"))
    await kg.purge_project("alpha")
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None
    assert await kg.get_last_scan_fingerprint("dbt", "/q/manifest.json") == "b"


@pytest.mark.asyncio
async def test_purge_project_clears_runs_of_connectors_owning_its_entities(
    kg: KnowledgeGraph,
) -> None:
    # Prisma entities live in project "prisma" while its scan run has no project.
    await kg.upsert_entity(Entity(
        id="prisma.User", name="User", type=EntityType.TABLE,
        source_connector="prisma", project="prisma",
    ))
    await kg.record_scan_run(ScanRun(
        connector="prisma", source="/p/schema.prisma", project="", fingerprint="x",
    ))
    await kg.record_scan_run(_run("keep", project="alpha"))
    await kg.purge_project("prisma")
    assert await kg.get_last_scan_fingerprint("prisma", "/p/schema.prisma") is None
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") == "keep"


@pytest.mark.asyncio
async def test_purge_project_keeps_other_projects_of_the_same_connector(
    kg: KnowledgeGraph,
) -> None:
    await kg.upsert_entity(_entity("orders", project="shop"))
    await kg.upsert_entity(_entity("ledger", project="finance"))
    await kg.record_scan_run(_run("s", project="shop", source="/shop/manifest.json"))
    await kg.record_scan_run(_run("f", project="finance", source="/finance/manifest.json"))
    await kg.purge_project("shop")
    assert await kg.get_last_scan_fingerprint("dbt", "/shop/manifest.json") is None
    assert await kg.get_last_scan_fingerprint("dbt", "/finance/manifest.json") == "f"


@pytest.mark.asyncio
async def test_purge_all_clears_scan_runs(kg: KnowledgeGraph) -> None:
    await kg.record_scan_run(_run("a"))
    await kg.purge_all()
    assert await kg.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None


@pytest.mark.asyncio
async def test_has_entities(kg: KnowledgeGraph) -> None:
    assert await kg.has_entities() is False
    await kg.upsert_entity(_entity("orders"))
    assert await kg.has_entities() is True


# ── change events ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_save_change_event(kg: KnowledgeGraph) -> None:
    event = ChangeEvent(
        type=ChangeType.SEMANTIC,
        source_entity_id="model.test.orders",
        change={"description": "new meaning"},
    )
    await kg.save_change_event(event)
    # Verify it's persisted by re-saving (upsert should not error)
    await kg.save_change_event(event)


# ── get_all_entities_with_definitions ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_all_entities_with_definitions(kg: KnowledgeGraph) -> None:
    a = await kg.upsert_entity_by_name(_entity("a"))
    b = await kg.upsert_entity_by_name(_entity("b"))
    written_at = datetime(2025, 3, 14, 9, 30, tzinfo=UTC)
    await kg.upsert_definition(
        Definition(
            entity_id=a.id, description="defined", version=1, created_by="user_created",
            created_at=written_at,
        )
    )
    pairs = await kg.get_all_entities_with_definitions()
    d = {e.id: defn for e, defn in pairs}
    assert d[a.id] is not None
    assert d[a.id].created_at == written_at
    assert d[b.id] is None


# ── search_entities ───────────────────────────────────────────────────────────

async def _seed_search_graph(kg: GraphStore) -> None:
    """A jaffle-shop-shaped graph: models, a column and a proposed metric."""
    for name in ("orders", "stg_orders", "customers"):
        await kg.upsert_entity(
            Entity(id=f"model.shop.{name}", name=name, type=EntityType.MODEL,
                   source_connector="dbt", project="shop")
        )
    await kg.upsert_entity(
        Entity(id="model.shop.customers.average_order_value", name="average_order_value",
               type=EntityType.COLUMN, source_connector="dbt", project="shop")
    )
    await kg.upsert_entity(
        Entity(id="metric.shop.average_order_value", name="average_order_value",
               type=EntityType.METRIC, source_connector="user", project="shop",
               status=EntityStatus.PROPOSED)
    )
    await kg.upsert_definition(
        Definition(entity_id="metric.shop.average_order_value", version=1, created_by="user",
                   description="Revenue divided by order count.\nExcludes refunds.")
    )


@pytest.mark.asyncio
async def test_search_entities_matches_words_across_separators(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    hits = await kg.search_entities("Average Order")
    ids = [e.id for e, _ in hits]
    assert ids == ["metric.shop.average_order_value", "model.shop.customers.average_order_value"]
    entity, definition = hits[0]
    assert entity.status == EntityStatus.PROPOSED
    assert definition is not None
    assert definition.description.startswith("Revenue divided")
    assert hits[1][1] is None


@pytest.mark.asyncio
async def test_search_entities_exact_name_ranks_first(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    hits = await kg.search_entities("orders", entity_type=EntityType.MODEL)
    assert [e.id for e, _ in hits] == ["model.shop.orders", "model.shop.stg_orders"]


@pytest.mark.asyncio
async def test_search_entities_matches_id(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    hits = await kg.search_entities("model.shop.customers")
    assert hits[0][0].id == "model.shop.customers"
    # The column's ID contains the model ID, so it matches too, ranked below.
    assert "model.shop.customers.average_order_value" in [e.id for e, _ in hits]


@pytest.mark.asyncio
async def test_search_entities_type_filter_and_limit(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    hits = await kg.search_entities("average", entity_type=EntityType.METRIC)
    assert [e.id for e, _ in hits] == ["metric.shop.average_order_value"]
    assert len(await kg.search_entities("shop", limit=2)) == 2


@pytest.mark.asyncio
async def test_search_entities_treats_like_wildcards_literally(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    assert await kg.search_entities("%") == []
    assert await kg.search_entities("ord%rs") == []
    assert await kg.search_entities("   ") == []
    assert await kg.search_entities("no_such_thing") == []


@pytest.mark.asyncio
async def test_search_entities_exact_name_with_double_underscore_ranks_first(
    kg: GraphStore,
) -> None:
    for name in ("stg_shop__orders", "stg_shop_orders_v2", "x_stg_shop__orders"):
        await kg.upsert_entity(
            Entity(id=f"model.shop.{name}", name=name, type=EntityType.MODEL,
                   source_connector="dbt", project="shop")
        )
    hits = await kg.search_entities("stg_shop__orders")
    assert hits[0][0].id == "model.shop.stg_shop__orders"


@pytest.mark.asyncio
async def test_search_entities_folds_dots_in_names(kg: GraphStore) -> None:
    await kg.upsert_entity(
        Entity(id="view.analytics.orders", name="analytics.orders", type=EntityType.VIEW,
               source_connector="sql_views", project="shop")
    )
    await kg.upsert_entity(
        Entity(id="view.analytics.orders_daily", name="analytics_orders_daily",
               type=EntityType.VIEW, source_connector="sql_views", project="shop")
    )
    hits = await kg.search_entities("analytics orders")
    assert [e.id for e, _ in hits] == ["view.analytics.orders", "view.analytics.orders_daily"]


@pytest.mark.asyncio
async def test_search_entities_ignores_terms_beyond_the_cap(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    # Ten matching words, then words no entity contains: only the first ten count.
    query = " ".join(["orders"] * 10 + ["zzz", "yyy"])
    hits = await kg.search_entities(query)
    assert hits[0][0].id == "model.shop.orders"


@pytest.mark.asyncio
async def test_search_entities_limit_below_one_returns_nothing(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    assert await kg.search_entities("orders", limit=0) == []
    assert await kg.search_entities("orders", limit=-1) == []


@pytest.mark.asyncio
async def test_search_entities_attaches_definitions_after_limit(kg: GraphStore) -> None:
    await _seed_search_graph(kg)
    await kg.upsert_definition(
        Definition(entity_id="metric.shop.average_order_value", version=2, created_by="user",
                   description="Net revenue divided by order count.")
    )
    hits = await kg.search_entities("average_order_value", limit=1)
    assert len(hits) == 1
    entity, definition = hits[0]
    assert entity.id == "metric.shop.average_order_value"
    assert definition is not None
    assert definition.version == 2


# ── proposed entities + status migration + binding ────────────────────────────

_OLD_ENTITIES_SCHEMA = """
CREATE TABLE entities (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    source_connector TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@pytest.mark.asyncio
async def test_status_migration_adds_column_and_defaults_bound(tmp_path: Path) -> None:
    """A graph.db created before the status column upgrades cleanly, and its
    pre-existing rows default to bound."""
    db_path = tmp_path / "graph.db"
    async with aiosqlite.connect(str(db_path)) as raw:
        await raw.executescript(_OLD_ENTITIES_SCHEMA)
        await raw.execute(
            "INSERT INTO entities "
            "(id, name, type, source_connector, project, created_at, updated_at) "
            "VALUES ('e1', 'orders', 'model', 'dbt', 'test', "
            "'2024-01-01T00:00:00', '2024-01-01T00:00:00')"
        )
        await raw.commit()

    graph = KnowledgeGraph(db_path=db_path)
    await graph.connect()
    try:
        existing = await graph.get_entity_by_id("e1")
        assert existing is not None
        assert existing.status == EntityStatus.BOUND
    finally:
        await graph.close()

    # Re-opening is a no-op (idempotent).
    graph2 = KnowledgeGraph(db_path=db_path)
    await graph2.connect()
    try:
        assert (await graph2.get_entity_by_id("e1")).status == EntityStatus.BOUND
    finally:
        await graph2.close()


@pytest.mark.asyncio
async def test_get_proposed_and_reconcile_candidates(kg: KnowledgeGraph) -> None:
    proposed = Entity(name="nrr", type=EntityType.METRIC, source_connector="proposed",
                      project="test", status=EntityStatus.PROPOSED)
    await kg.upsert_entity(proposed)
    model = _entity("orders")  # bound dbt model
    await kg.upsert_entity(model)

    proposed_list = await kg.get_proposed_entities()
    assert [e.id for e in proposed_list] == [proposed.id]

    candidates = await kg.get_reconcile_candidates()
    assert model.id in {e.id for e in candidates}
    assert proposed.id not in {e.id for e in candidates}


@pytest.mark.asyncio
async def test_reconcile_candidates_include_bound_metrics(kg: KnowledgeGraph) -> None:
    scanned = Entity(id="metric.test.nrr", name="nrr", type=EntityType.METRIC,
                     source_connector="dbt", project="test")
    await kg.upsert_entity(scanned)
    candidates = await kg.get_reconcile_candidates()
    assert scanned.id in {e.id for e in candidates}


@pytest.mark.asyncio
async def test_scanned_metric_reconciles_with_defined_metric_by_id(kg: KnowledgeGraph) -> None:
    # `puxti define --project test` and a dbt metric share metric.test.<name>:
    # the scan's upsert binds the proposed entity in place and keeps its definition.
    defined = Entity(id="metric.test.nrr", name="nrr", type=EntityType.METRIC,
                     source_connector="proposed", project="test",
                     status=EntityStatus.PROPOSED)
    await kg.upsert_entity(defined)
    await kg.upsert_definition(Definition(
        entity_id=defined.id, description="net revenue retention", version=1, created_by="user"))

    await kg.upsert_entity(Entity(id="metric.test.nrr", name="nrr", type=EntityType.METRIC,
                                  source_connector="dbt", project="test"))

    entity = await kg.get_entity_by_id("metric.test.nrr")
    assert entity.status == EntityStatus.BOUND
    assert entity.source_connector == "dbt"
    assert (await kg.get_all_entity_ids()).count("metric.test.nrr") == 1
    assert await kg.get_proposed_entities() == []
    latest = await kg.get_latest_definition("metric.test.nrr")
    assert latest.created_by == "user_created"


@pytest.mark.asyncio
async def test_bind_entity_carries_definition_and_edges(kg: KnowledgeGraph) -> None:
    proposed = Entity(name="nrr", type=EntityType.METRIC, source_connector="proposed",
                      project="test", status=EntityStatus.PROPOSED)
    await kg.upsert_entity(proposed)
    await kg.upsert_definition(Definition(
        entity_id=proposed.id, description="net revenue retention", version=1, created_by="user"))

    upstream = _entity("revenue")
    await kg.upsert_entity(upstream)
    await kg.upsert_semantic_edge(_sedge(proposed.id, upstream.id))

    target = _entity("fct_nrr")
    await kg.upsert_entity(target)

    await kg.bind_entity(proposed.id, target.id)

    # Placeholder gone.
    assert await kg.get_entity_by_id(proposed.id) is None
    assert await kg.get_proposed_entities() == []
    # Definition carried onto the target.
    defn = await kg.get_latest_definition(target.id)
    assert defn is not None and defn.description == "net revenue retention"
    # Semantic edge re-pointed to the target.
    edges = await kg.get_entity_semantic_edges(target.id)
    assert any(e.from_entity_id == target.id and e.to_entity_id == upstream.id for e in edges)


@pytest.mark.asyncio
async def test_bind_entity_dedups_and_drops_self_loops(kg: KnowledgeGraph) -> None:
    proposed = Entity(name="nrr", type=EntityType.METRIC, source_connector="proposed",
                      project="test", status=EntityStatus.PROPOSED)
    await kg.upsert_entity(proposed)
    target = _entity("fct_nrr")
    await kg.upsert_entity(target)
    upstream = _entity("revenue")
    await kg.upsert_entity(upstream)

    # Edge proposed→target would become a self-loop after binding → dropped.
    await kg.upsert_semantic_edge(_sedge(proposed.id, target.id))
    # Duplicate edge already present on the target → de-duped, no error.
    await kg.upsert_semantic_edge(_sedge(proposed.id, upstream.id))
    await kg.upsert_semantic_edge(_sedge(target.id, upstream.id))

    await kg.bind_entity(proposed.id, target.id)

    edges = await kg.get_entity_semantic_edges(target.id)
    assert not any(e.from_entity_id == target.id and e.to_entity_id == target.id for e in edges)
    to_upstream = [
        e for e in edges if e.to_entity_id == upstream.id and e.from_entity_id == target.id
    ]
    assert len(to_upstream) == 1


@pytest.mark.asyncio
async def test_bind_entity_is_single_transaction(kg: KnowledgeGraph) -> None:
    """The whole bind must be one transaction: the definition copy must not commit
    mid-bind (which would let a later failure leave a half-done bind)."""
    if not isinstance(kg, SqliteKnowledgeGraph):
        pytest.skip("commit-counting inspects the SQLite connection; Postgres atomicity "
                    "is covered by the shared bind_entity test under its transaction")
    proposed = Entity(name="nrr", type=EntityType.METRIC, source_connector="proposed",
                      project="test", status=EntityStatus.PROPOSED)
    await kg.upsert_entity(proposed)
    await kg.upsert_definition(Definition(
        entity_id=proposed.id, description="net revenue retention", version=1, created_by="user"))
    target = _entity("fct_nrr")
    await kg.upsert_entity(target)

    original_commit = kg._db.commit
    calls = {"n": 0}

    async def counting_commit():
        calls["n"] += 1
        return await original_commit()

    kg._db.commit = counting_commit
    try:
        await kg.bind_entity(proposed.id, target.id)
    finally:
        kg._db.commit = original_commit

    assert calls["n"] == 1  # one commit for the whole bind, not one per write
    defn = await kg.get_latest_definition(target.id)
    assert defn is not None and defn.description == "net revenue retention"


@pytest.mark.asyncio
async def test_get_all_lineage_edges_excludes_dangling(kg: KnowledgeGraph) -> None:
    a = _entity("orders")
    b = _entity("raw_orders", EntityType.TABLE)
    await kg.upsert_entity(a)
    await kg.upsert_entity(b)
    await kg.upsert_edge(Edge(from_entity_id=a.id, to_entity_id=b.id,
                              type=EdgeType.DEPENDS_ON, connector="dbt"))
    # A dangling edge whose target is not a real entity must be excluded by the join.
    await kg.upsert_edge(Edge(from_entity_id=a.id, to_entity_id="sqlref.missing",
                              type=EdgeType.DEPENDS_ON, connector="dbt"))
    pairs = {(e.from_entity_id, e.to_entity_id) for e in await kg.get_all_lineage_edges()}
    assert (a.id, b.id) in pairs
    assert all(not target.startswith("sqlref.") for _, target in pairs)


@pytest.mark.asyncio
async def test_concurrent_operations_on_shared_instance(kg: GraphStore) -> None:
    """Overlapping operations on one shared graph instance must not error.

    The MCP server reuses a single graph across tool handlers that can run
    concurrently. The Postgres backend serializes operations on its one
    connection; without that, asyncpg raises "another operation is in progress"
    and this fails. (SQLite serializes internally and passes trivially.)"""
    entities = [_entity(f"m{i}") for i in range(10)]
    await asyncio.gather(*(kg.upsert_entity(e) for e in entities))

    async def read_cycle(e: Entity) -> None:
        assert await kg.get_entity_by_id(e.id) is not None
        await kg.get_all_entity_ids()
        await kg.get_structural_dependents(e.id)

    await asyncio.gather(*(read_cycle(e) for e in entities))

    stored = set(await kg.get_all_entity_ids())
    assert {e.id for e in entities}.issubset(stored)


@pytest.mark.asyncio
async def test_postgres_connect_cleans_up_on_setup_failure():
    """If schema setup fails after the socket opens, connect() must terminate the
    connection and reset _conn, so the Postgres session isn't leaked and a later
    connect() can retry cleanly. Mocked — runs without a live database."""
    from unittest.mock import AsyncMock, MagicMock, patch

    fake_conn = MagicMock()
    fake_conn.execute = AsyncMock(side_effect=RuntimeError("schema boom"))
    fake_conn.terminate = MagicMock()

    graph = PostgresKnowledgeGraph("postgresql://u:p@h:5432/db")
    with patch("asyncpg.connect", AsyncMock(return_value=fake_conn)):
        with pytest.raises(RuntimeError, match="schema boom"):
            await graph.connect()

    fake_conn.terminate.assert_called_once()
    assert graph._conn is None


@pytest.mark.asyncio
async def test_read_only_connect_on_missing_file_creates_nothing(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "graph.db"
    graph = SqliteKnowledgeGraph(db_path)
    await graph.connect(read_only=True)
    try:
        assert await graph.has_entities() is False
        assert await graph.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None
    finally:
        await graph.close()
    assert not db_path.parent.exists()


@pytest.mark.asyncio
async def test_read_only_connect_leaves_an_old_schema_untouched(tmp_path: Path) -> None:
    db_path = tmp_path / "graph.db"
    async with aiosqlite.connect(str(db_path)) as raw:
        await raw.executescript(_OLD_ENTITIES_SCHEMA)
        await raw.commit()

    graph = SqliteKnowledgeGraph(db_path)
    await graph.connect(read_only=True)
    try:
        assert await graph.get_last_scan_fingerprint("dbt", "/p/manifest.json") is None
    finally:
        await graph.close()

    async with aiosqlite.connect(str(db_path)) as raw:
        async with raw.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            tables = {row[0] for row in await cur.fetchall()}
    assert "scan_runs" not in tables


# ── transitive structural dependents ─────────────────────────────────────────


async def _chain(kg: KnowledgeGraph, *names: str) -> list[Entity]:
    """Entities where each one depends on the one before it."""
    entities = [await kg.upsert_entity_by_name(_entity(n)) for n in names]
    for parent, child in zip(entities, entities[1:]):
        await kg.upsert_edge(
            Edge(
                from_entity_id=child.id,
                to_entity_id=parent.id,
                type=EdgeType.DEPENDS_ON,
                connector="test",
            )
        )
    return entities


@pytest.mark.asyncio
async def test_structural_dependents_with_depth_walks_every_hop(kg: KnowledgeGraph) -> None:
    model, dataset, chart, dashboard = await _chain(kg, "orders", "ds", "chart", "dash")
    # A shortcut, as a chart that reads a model column directly: chart → model.
    await kg.upsert_edge(
        Edge(
            from_entity_id=chart.id,
            to_entity_id=model.id,
            type=EdgeType.DEPENDS_ON,
            connector="test",
        )
    )
    deps = {e.name: hop for e, hop in await kg.get_structural_dependents_with_depth(model.id)}
    assert deps == {"ds": 1, "chart": 1, "dash": 2}  # shortest hop wins


@pytest.mark.asyncio
async def test_structural_dependents_with_depth_survives_a_cycle(kg: KnowledgeGraph) -> None:
    a, b = await _chain(kg, "a", "b")
    await kg.upsert_edge(
        Edge(from_entity_id=a.id, to_entity_id=b.id, type=EdgeType.DEPENDS_ON, connector="test")
    )
    deps = await kg.get_structural_dependents_with_depth(a.id)
    assert [(e.name, hop) for e, hop in deps] == [("b", 1)]  # never the entity itself


@pytest.mark.asyncio
async def test_structural_dependents_with_depth_empty_without_dependents(
    kg: KnowledgeGraph,
) -> None:
    (alone,) = await _chain(kg, "alone")
    assert await kg.get_structural_dependents_with_depth(alone.id) == []


async def _put(kg: KnowledgeGraph, entity_id: str, etype: EntityType, *deps: str) -> None:
    """Upsert an entity with a fixed ID, depending on the given IDs."""
    name = entity_id.rsplit(".", 1)[-1]
    await kg.upsert_entity(
        Entity(id=entity_id, name=name, type=etype, source_connector="dbt", project="p")
    )
    for dep in deps:
        await kg.upsert_edge(
            Edge(from_entity_id=entity_id, to_entity_id=dep, type=EdgeType.DEPENDS_ON, connector="t")
        )


@pytest.mark.asyncio
async def test_column_with_bi_edges_still_lists_the_models_downstream(kg: KnowledgeGraph) -> None:
    """A chart reading a column gives the column direct edges; the dbt models that
    read its model must still appear, since dbt has no column-level lineage."""
    await _put(kg, "model.p.orders", EntityType.MODEL)
    await _put(kg, "model.p.orders.amount", EntityType.COLUMN)
    await _put(kg, "model.p.customer_orders", EntityType.MODEL, "model.p.orders")
    await _put(kg, "model.p.ltv", EntityType.MODEL, "model.p.customer_orders")
    await _put(kg, "chart.bi.revenue", EntityType.CHART, "model.p.orders.amount")

    one_hop = {e.id for e in await kg.get_structural_dependents("model.p.orders.amount")}
    assert one_hop == {"chart.bi.revenue", "model.p.customer_orders"}

    deps = await kg.get_structural_dependents_with_depth("model.p.orders.amount")
    assert {e.id: hop for e, hop in deps} == {
        "chart.bi.revenue": 1,
        "model.p.customer_orders": 1,
        "model.p.ltv": 2,
    }


@pytest.mark.asyncio
async def test_name_fallback_keeps_walking_downstream(kg: KnowledgeGraph) -> None:
    """A column with no edges of its own falls back to its model's dependents,
    and the walk continues from each of them."""
    await _put(kg, "model.p.orders", EntityType.MODEL)
    await _put(kg, "dataset.bi.orders", EntityType.DATASET, "model.p.orders")
    await _put(kg, "chart.bi.c", EntityType.CHART, "dataset.bi.orders")
    await _put(kg, "dashboard.bi.d", EntityType.DASHBOARD, "chart.bi.c")

    deps = await kg.get_structural_dependents_with_depth("model.p.orders.status")
    assert {e.id: hop for e, hop in deps} == {
        "dataset.bi.orders": 1,
        "chart.bi.c": 2,
        "dashboard.bi.d": 3,
    }


@pytest.mark.asyncio
async def test_structural_walk_has_no_depth_cap(kg: KnowledgeGraph) -> None:
    """25 models in a row, then a dataset, chart and dashboard: all are reached."""
    ids = [f"model.p.m{i:02d}" for i in range(25)]
    await _put(kg, ids[0], EntityType.MODEL)
    for prev, cur in zip(ids, ids[1:]):
        await _put(kg, cur, EntityType.MODEL, prev)
    await _put(kg, "dataset.bi.d", EntityType.DATASET, ids[-1])
    await _put(kg, "chart.bi.c", EntityType.CHART, "dataset.bi.d")
    await _put(kg, "dashboard.bi.x", EntityType.DASHBOARD, "chart.bi.c")

    deps = {e.id: hop for e, hop in await kg.get_structural_dependents_with_depth(ids[0])}
    assert deps["dataset.bi.d"] == 25
    assert deps["dashboard.bi.x"] == 27


@pytest.mark.asyncio
async def test_column_fallback_stays_in_its_own_project(kg: KnowledgeGraph) -> None:
    """Projects p and q both have `orders`; a p column must not list q's consumers."""
    await _put(kg, "model.p.orders", EntityType.MODEL)
    await _put(kg, "model.q.orders", EntityType.MODEL)
    await _put(kg, "model.p.orders.amount", EntityType.COLUMN)
    await _put(kg, "model.p.revenue", EntityType.MODEL, "model.p.orders")
    await _put(kg, "model.q.refunds", EntityType.MODEL, "model.q.orders")
    await _put(kg, "chart.bi.c", EntityType.CHART, "model.p.orders.amount")

    one_hop = {e.id for e in await kg.get_structural_dependents("model.p.orders.amount")}
    assert one_hop == {"chart.bi.c", "model.p.revenue"}
    deps = {e.id for e, _ in await kg.get_structural_dependents_with_depth("model.p.orders.amount")}
    assert deps == {"chart.bi.c", "model.p.revenue"}


# ── scan run parts and checkout (#108) ───────────────────────────────────────

_PARTS = dict(
    inputs_digest="i" * 64, settings_digest="s" * 64, puxti_version="0.9.0",
    git_commit="a" * 40, git_branch="main",
)

# scan_runs as it shipped before the parts and checkout columns.
_OLD_SCAN_RUNS_SCHEMA = """
CREATE TABLE scan_runs (
    id TEXT PRIMARY KEY,
    connector TEXT NOT NULL,
    source TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    scanned_at TEXT NOT NULL
);
"""
_OLD_SCAN_RUN_ROW = (
    "INSERT INTO scan_runs (id, connector, source, project, fingerprint, scanned_at) "
    "VALUES ('r1', 'dbt', '/p/manifest.json', 'alpha', 'old', '2026-01-01T00:00:00+00:00')"
)


@pytest.mark.asyncio
async def test_scan_run_parts_and_checkout_round_trip(kg: KnowledgeGraph) -> None:
    await kg.record_scan_run(_run("fp").model_copy(update=_PARTS))
    for run in (
        await kg.get_last_scan_run("dbt", "/p/manifest.json"),
        await kg.get_last_project_scan_run("dbt", "alpha"),
    ):
        assert run is not None
        assert run.model_dump(include=set(_PARTS)) == _PARTS


@pytest.mark.asyncio
async def test_scan_run_without_checkout_reads_back_none(kg: KnowledgeGraph) -> None:
    await kg.record_scan_run(_run("fp"))
    run = await kg.get_last_scan_run("dbt", "/p/manifest.json")
    assert (run.git_commit, run.git_branch, run.puxti_version) == (None, None, None)


@pytest.mark.asyncio
async def test_scan_runs_migration_keeps_old_rows(tmp_path: Path) -> None:
    """A graph.db whose scan_runs predates the new columns upgrades on connect:
    old rows read back with None parts, and new runs record them."""
    db_path = tmp_path / "graph.db"
    async with aiosqlite.connect(str(db_path)) as raw:
        await raw.executescript(_OLD_SCAN_RUNS_SCHEMA)
        await raw.execute(_OLD_SCAN_RUN_ROW)
        await raw.commit()

    for _ in range(2):  # re-opening is a no-op
        graph = KnowledgeGraph(db_path=db_path)
        await graph.connect()
        try:
            old = await graph.get_last_scan_run("dbt", "/p/manifest.json")
            assert (old.fingerprint, old.git_commit, old.inputs_digest) == ("old", None, None)
        finally:
            await graph.close()

    graph = KnowledgeGraph(db_path=db_path)
    await graph.connect()
    try:
        await graph.record_scan_run(_run("new", at=5).model_copy(update=_PARTS))
        new = await graph.get_last_scan_run("dbt", "/p/manifest.json")
        assert new.model_dump(include=set(_PARTS)) == _PARTS
    finally:
        await graph.close()


@pytest.mark.asyncio
async def test_read_only_connect_reads_an_old_scan_runs_table(tmp_path: Path) -> None:
    """`puxti health` and `scan --if-changed --dry-run` open read-only, which
    skips migrations: an old scan_runs still reads, with None for new columns,
    and is left as it was."""
    db_path = tmp_path / "graph.db"
    async with aiosqlite.connect(str(db_path)) as raw:
        await raw.executescript(_OLD_SCAN_RUNS_SCHEMA)
        await raw.execute(_OLD_SCAN_RUN_ROW)
        await raw.commit()

    graph = SqliteKnowledgeGraph(db_path)
    await graph.connect(read_only=True)
    try:
        run = await graph.get_last_project_scan_run("dbt", "alpha")
        assert (run.fingerprint, run.git_commit, run.settings_digest) == ("old", None, None)
    finally:
        await graph.close()

    async with aiosqlite.connect(str(db_path)) as raw:
        async with raw.execute("PRAGMA table_info(scan_runs)") as cur:
            columns = {row[1] for row in await cur.fetchall()}
    assert "git_commit" not in columns


@pytest.mark.asyncio
async def test_postgres_scan_runs_migration_keeps_old_rows() -> None:
    """The Postgres twin of the SQLite migration test, read-only included."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; skipping Postgres backend tests")
    import asyncpg

    schema = f"puxti_test_{uuid4().hex}"
    admin = await asyncpg.connect(url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    await admin.close()
    dsn = _with_search_path(url, schema)
    try:
        raw = await asyncpg.connect(dsn)
        await raw.execute(_OLD_SCAN_RUNS_SCHEMA)
        await raw.execute(_OLD_SCAN_RUN_ROW)
        await raw.close()

        reader = PostgresKnowledgeGraph(dsn)
        await reader.connect(read_only=True)
        try:
            run = await reader.get_last_scan_run("dbt", "/p/manifest.json")
            assert (run.fingerprint, run.git_commit) == ("old", None)
        finally:
            await reader.close()

        for _ in range(2):  # re-opening is a no-op
            graph = PostgresKnowledgeGraph(dsn)
            await graph.connect()
            try:
                old = await graph.get_last_scan_run("dbt", "/p/manifest.json")
                assert (old.fingerprint, old.git_commit) == ("old", None)
            finally:
                await graph.close()

        graph = PostgresKnowledgeGraph(dsn)
        await graph.connect()
        try:
            await graph.record_scan_run(_run("new", at=5).model_copy(update=_PARTS))
            new = await graph.get_last_scan_run("dbt", "/p/manifest.json")
            assert new.model_dump(include=set(_PARTS)) == _PARTS
        finally:
            await graph.close()
    finally:
        admin = await asyncpg.connect(url)
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def test_provenance_enum_rejects_free_form_strings() -> None:
    from pydantic import ValidationError

    from puxti.models import Provenance

    with pytest.raises(ValidationError):
        Definition(entity_id="model.p.orders", description="test", created_by="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SemanticEdge(
            from_entity_id="model.p.a",
            to_entity_id="model.p.b",
            type=EdgeType.DERIVED_FROM,
            description="test",
            created_by="freeform",  # type: ignore[arg-type]
        )

    d = Definition(entity_id="model.p.orders", description="test", created_by=Provenance.PARSED)
    assert d.created_by is Provenance.PARSED
    assert d.created_by == "parsed"


@pytest.mark.asyncio
async def test_migrate_legacy_provenance_values(tmp_path) -> None:
    import aiosqlite

    from puxti.models import Provenance

    db_path = tmp_path / "legacy.db"
    graph = KnowledgeGraph(db_path=db_path)
    await graph.connect()
    try:
        await graph._db.execute("PRAGMA user_version = 0")
        # Insert raw legacy rows directly to simulate a pre-enum database.
        now = "2026-01-01T00:00:00+00:00"
        for idx, legacy in enumerate(("scan", "llm", "import", "user", "correct")):
            eid = f"model.p.e{idx}"
            await graph._db.execute(
                "INSERT INTO entities "
                "(id, name, type, source_connector, project, status, created_at, updated_at) "
                "VALUES (?, ?, 'model', 'dbt', 'p', 'bound', ?, ?)",
                (eid, f"e{idx}", now, now),
            )
            await graph._db.execute(
                "INSERT INTO definitions "
                "(id, entity_id, description, version, created_by, change_event_id, created_at) "
                "VALUES (?, ?, ?, 1, ?, NULL, ?)",
                (f"def-{idx}", eid, f"desc {legacy}", legacy, now),
            )
            await graph._db.execute(
                "INSERT INTO semantic_edges "
                "(from_id, to_id, type, description, created_by, created_at) "
                "VALUES (?, ?, 'derived_from', ?, ?, ?)",
                (eid, "model.p.e0", f"edge {legacy}", legacy, now),
            )
        await graph._db.commit()
    finally:
        await graph.close()

    # Re-opening runs _migrate() and normalizes all legacy values in-place.
    migrated = KnowledgeGraph(db_path=db_path)
    await migrated.connect()
    try:
        expected = [
            Provenance.LLM_INFERRED,
            Provenance.USER_CONFIRMED,
            Provenance.PARSED,
            Provenance.USER_CREATED,
            Provenance.USER_CREATED,
        ]
        for idx, want in enumerate(expected):
            defn = await migrated.get_latest_definition(f"model.p.e{idx}")
            assert defn is not None
            assert defn.created_by is want

        edges = await migrated.get_entity_semantic_edges("model.p.e0")
        assert edges and any(e.created_by is Provenance.LLM_INFERRED for e in edges)
    finally:
        await migrated.close()

    # Verify raw SQLite rows were migrated (no legacy strings left on disk).
    async with aiosqlite.connect(db_path) as raw:
        async with raw.execute("SELECT DISTINCT created_by FROM definitions") as cur:
            def_values = {row[0] for row in await cur.fetchall()}
        async with raw.execute("SELECT DISTINCT created_by FROM semantic_edges") as cur:
            edge_values = {row[0] for row in await cur.fetchall()}
        async with raw.execute("PRAGMA user_version") as cur:
            assert await cur.fetchone() == (1,)
        async with raw.execute(
            "SELECT created_by FROM semantic_edges WHERE from_id = 'model.p.e4'"
        ) as cur:
            assert await cur.fetchone() == ("user_confirmed",)
    valid = {p.value for p in Provenance}
    assert def_values <= valid
    assert edge_values <= valid

    # Subsequent connects see user_version == 1 and skip the provenance UPDATEs.
    async with aiosqlite.connect(db_path) as raw:
        await raw.execute("UPDATE definitions SET created_by = 'scan' WHERE id = 'def-0'")
        await raw.commit()
    reopened = KnowledgeGraph(db_path=db_path)
    await reopened.connect()
    await reopened.close()
    async with aiosqlite.connect(db_path) as raw:
        async with raw.execute("SELECT created_by FROM definitions WHERE id = 'def-0'") as cur:
            assert await cur.fetchone() == ("scan",)


def test_legacy_provenance_inputs() -> None:
    assert (
        Definition(entity_id="a", description="d", created_by="user").created_by == "user_created"
    )
    edge = SemanticEdge(
        from_entity_id="a",
        to_entity_id="b",
        type=EdgeType.DERIVED_FROM,
        description="d",
        created_by="correct",
    )
    assert edge.created_by == "user_confirmed"


async def test_unknown_stored_provenance_is_protected(kg: GraphStore, caplog) -> None:
    a, b = _entity("a"), _entity("b")
    await kg.upsert_entity(a)
    await kg.upsert_entity(b)
    await kg.upsert_definition(Definition(entity_id=a.id, description="d", created_by="user"))
    await kg.upsert_semantic_edge(_sedge(a.id, b.id))
    conn = kg._conn if isinstance(kg, PostgresKnowledgeGraph) else kg._db
    await conn.execute("UPDATE definitions SET created_by = 'future_definition'")
    await conn.execute("UPDATE semantic_edges SET created_by = 'future_edge'")
    assert (await kg.get_latest_definition(a.id)).created_by == "user_created"
    by_id = {e.id: d for e, d in await kg.get_all_entities_with_definitions()}
    assert by_id[a.id] is not None
    assert by_id[a.id].created_by == "user_created"
    assert (await kg.get_entity_semantic_edges(a.id))[0].created_by == "user_created"
    assert "future_definition" in caplog.text
    assert "future_edge" in caplog.text


@pytest.mark.asyncio
async def test_postgres_migrate_provenance_sql_statements() -> None:
    """Exercise PostgresKnowledgeGraph._migrate() without TEST_DATABASE_URL."""
    executed: list[tuple[str, tuple[object, ...]]] = []

    class _FakeConn:
        async def execute(self, sql: str, *args: object) -> None:
            executed.append((sql, args))

        async def fetchval(self, sql: str, *args: object) -> None:
            return None  # marker absent: the provenance migration has not run

        def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
            return contextlib.nullcontext()

    graph = PostgresKnowledgeGraph("postgresql://unused")
    graph._conn = _FakeConn()
    await graph._migrate()

    def_updates = {
        args[1]: args[0]
        for sql, args in executed
        if sql == "UPDATE definitions SET created_by = $1 WHERE created_by = $2"
    }
    edge_updates = {
        args[1]: args[0]
        for sql, args in executed
        if sql == "UPDATE semantic_edges SET created_by = $1 WHERE created_by = $2"
    }
    assert def_updates == {
        "scan": "llm_inferred",
        "llm": "user_confirmed",
        "import": "parsed",
        "user": "user_created",
        "correct": "user_created",
    }
    assert edge_updates == {
        "scan": "llm_inferred",
        "llm": "user_confirmed",
        "import": "parsed",
        "user": "user_created",
        "correct": "user_confirmed",
    }


@pytest.mark.parametrize("kg", ["postgres"], indirect=True)
async def test_postgres_migrate_legacy_provenance_values(kg: PostgresKnowledgeGraph) -> None:
    target = _entity("target")
    await kg.upsert_entity(target)
    cases = [
        ("scan", "llm_inferred", "llm_inferred"),
        ("llm", "user_confirmed", "user_confirmed"),
        ("import", "parsed", "parsed"),
        ("user", "user_created", "user_created"),
        ("correct", "user_created", "user_confirmed"),
    ]
    for legacy, _, _ in cases:
        entity = _entity(legacy)
        await kg.upsert_entity(entity)
        await kg.upsert_definition(
            Definition(entity_id=entity.id, description=legacy, created_by="user")
        )
        await kg.upsert_semantic_edge(_sedge(entity.id, target.id))
    await kg._conn.execute("UPDATE definitions SET created_by = description")
    await kg._conn.execute(
        "UPDATE semantic_edges SET created_by = entities.name FROM entities "
        "WHERE from_id = entities.id"
    )
    # Simulate a graph created before the marker existed.
    await kg._conn.execute("DELETE FROM puxti_migrations")
    await kg.close()
    await kg.connect()
    rows = await kg._conn.fetch(
        "SELECT d.description, d.created_by, e.created_by FROM definitions d "
        "JOIN semantic_edges e ON e.from_id = d.entity_id"
    )
    assert sorted(map(tuple, rows)) == sorted(cases)


@pytest.mark.parametrize("kg", ["postgres"], indirect=True)
async def test_postgres_provenance_migration_runs_once(kg: PostgresKnowledgeGraph) -> None:
    entity = _entity("orders")
    await kg.upsert_entity(entity)
    await kg.upsert_definition(
        Definition(entity_id=entity.id, description="d", created_by="user")
    )
    # The marker is set, so a legacy value written later stays as written.
    await kg._conn.execute("UPDATE definitions SET created_by = 'scan'")
    await kg.close()
    await kg.connect()
    assert await kg._conn.fetchval("SELECT created_by FROM definitions") == "scan"
    assert await kg._conn.fetchval("SELECT count(*) FROM puxti_migrations") == 1


@pytest.mark.parametrize("kg", ["postgres"], indirect=True)
async def test_postgres_concurrent_connects_after_upgrade(kg: PostgresKnowledgeGraph) -> None:
    # A graph from before the marker table: concurrent first connects must not
    # race on creating it.
    await kg._conn.execute("DROP TABLE puxti_migrations")
    graphs = [PostgresKnowledgeGraph(kg._dsn) for _ in range(8)]
    try:
        await asyncio.gather(*(g.connect() for g in graphs))
        assert await kg._conn.fetchval("SELECT count(*) FROM puxti_migrations") == 1
    finally:
        for g in graphs:
            if g._conn is not None:
                await g.close()


def _lineage(from_id: str, to_id: str, connector: str = "dbt") -> Edge:
    return Edge(from_entity_id=from_id, to_entity_id=to_id,
                type=EdgeType.DEPENDS_ON, connector=connector)


async def _seed_lineage(kg: GraphStore, edges: list[Edge]) -> None:
    # Only edges between known entities are listed.
    for id_ in {i for e in edges for i in (e.from_entity_id, e.to_entity_id)}:
        await kg.upsert_entity(
            Entity(id=id_, name=id_, type=EntityType.TABLE, source_connector="test")
        )
    for e in edges:
        await kg.upsert_edge(e)


async def _listed(kg: GraphStore) -> set[tuple[str, str, str]]:
    return {(e.from_entity_id, e.to_entity_id, e.connector)
            for e in await kg.get_all_lineage_edges()}


async def test_replace_lineage(kg: GraphStore) -> None:
    await _seed_lineage(kg, [
        _lineage("a", "old"), _lineage("a", "same"), _lineage("gone", "old"),
        _lineage("a", "old", "dlt"),   # another connector's edge
        _lineage("b", "old"),          # an entity outside the scope
        _lineage("new", "new"),        # known IDs for the edge written below
    ])
    # More IDs than one IN (...) batch holds, with a duplicate edge.
    from_ids = ["a", *(f"m{i}" for i in range(600)), "gone"]
    edges = [_lineage("a", "same"), _lineage("a", "new"), _lineage("a", "new")]
    assert await kg.replace_lineage("dbt", from_ids, edges) == 2
    expected = {
        ("a", "same", "dbt"), ("a", "new", "dbt"), ("a", "old", "dlt"),
        ("b", "old", "dbt"), ("new", "new", "dbt"),
    }
    assert await _listed(kg) == expected
    assert await kg.replace_lineage("dbt", from_ids, edges) == 0
    assert await kg.replace_lineage("dbt", [], []) == 0
    assert await _listed(kg) == expected


async def test_replace_lineage_is_all_or_nothing(kg: GraphStore) -> None:
    await _seed_lineage(kg, [_lineage("a", "old")])
    broken = _lineage("a", "new").model_copy(update={"to_entity_id": None})
    with pytest.raises(Exception):
        await kg.replace_lineage("dbt", ["a"], [broken])
    assert await _listed(kg) == {("a", "old", "dbt")}
    await kg.upsert_edge(_lineage("old", "a"))  # the connection still works
    assert len(await _listed(kg)) == 2


async def test_replace_lineage_keeps_unread_targets_of_unresolved_references(
    kg: GraphStore,
) -> None:
    for id_, connector in (
        ("v", "sql_views"), ("w", "sql_views"), ("m", "dbt"), ("t", "prisma"), ("t2", "prisma"),
    ):
        await kg.upsert_entity(Entity(id=id_, name=id_, type=EntityType.TABLE,
                                      source_connector=connector))
    views = "sql_views"
    for e in (_lineage("v", "m", views), _lineage("v", "t", views), _lineage("w", "t2", views)):
        await kg.upsert_edge(e)
    # Prisma was not read. v still has a reference nobody owns; w has none left.
    edges = [_lineage("v", "sqlref.users", views)]
    assert await kg.replace_lineage(views, ["v", "w"], edges, {"dbt", "sql_views"}) == 2
    assert await _listed(kg) == {("v", "t", views)}
    # Prisma was read and does not have it.
    assert await kg.replace_lineage(views, ["v", "w"], edges, {"sql_views", "prisma"}) == 1
    assert await _listed(kg) == set()


@pytest.mark.parametrize("kg", ["postgres"], indirect=True)
async def test_concurrent_replace_lineage_does_not_deadlock(kg: PostgresKnowledgeGraph) -> None:
    edges = [_lineage(f"m{i}", f"m{i + 1}") for i in range(3000)]
    ids = [e.from_entity_id for e in edges]
    other = PostgresKnowledgeGraph(kg._dsn)
    await other.connect()
    try:
        for _ in range(3):
            await asyncio.gather(
                kg.replace_lineage("dbt", ids, edges),
                other.replace_lineage("dbt", ids, edges[::-1]),
            )
        assert await kg._conn.fetchval("SELECT count(*) FROM lineage_edges") == 3000
    finally:
        await other.close()


async def test_get_connector_entity_ids(kg: GraphStore) -> None:
    for id_, connector in (("m1", "dbt"), ("m2", "dbt"), ("v", "sql_views")):
        await kg.upsert_entity(Entity(id=id_, name=id_, type=EntityType.MODEL,
                                      source_connector=connector))
    assert await kg.get_connector_entity_ids("dbt") == ["m1", "m2"]
    assert await kg.get_connector_entity_ids("bi") == []
