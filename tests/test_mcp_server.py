"""Tests for the MCP server tool functions."""
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from puxti.models import EntityStatus

# ── helpers ───────────────────────────────────────────────────────────────────


def _mock_entity(entity_id: str, name: str, etype: str = "model", project: str = "jaffle_shop",
                 status: EntityStatus = EntityStatus.BOUND):
    e = MagicMock()
    e.id = entity_id
    e.name = name
    e.type = MagicMock(value=etype)
    e.source_connector = "dbt"
    e.project = project
    e.status = status
    return e


def _mock_graph(
    entity=None, semantic_deps=None, structural_deps=None, definition=None, edges=None,
    history=None,
):
    g = AsyncMock()
    g.get_entity_by_id = AsyncMock(return_value=entity)
    g.get_semantic_dependents_with_depth = AsyncMock(return_value=semantic_deps or [])
    g.get_structural_dependents = AsyncMock(return_value=structural_deps or [])
    g.get_structural_dependents_with_depth = AsyncMock(
        return_value=[(d, 1) for d in structural_deps or []]
    )
    g.get_latest_definition = AsyncMock(return_value=definition)
    g.get_entity_semantic_edges = AsyncMock(return_value=edges or [])
    g.get_definition_history = AsyncMock(return_value=history or [])
    return g


# ── impact_of_change ──────────────────────────────────────────────────────────


async def test_impact_of_change_entity_not_found():
    graph = _mock_graph(entity=None)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(await impact_of_change(entity_id="model.jaffle_shop.missing"))
    assert "error" in result


async def test_impact_of_change_no_dependents():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    graph = _mock_graph(entity=entity)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(await impact_of_change(entity_id="model.jaffle_shop.orders"))
    assert result["entity_id"] == "model.jaffle_shop.orders"
    assert result["total_count"] == 0
    assert result["dependents"] == []


async def test_impact_of_change_returns_semantic_dependents():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    dep = _mock_entity("model.jaffle_shop.customers", "customers")
    graph = _mock_graph(entity=entity, semantic_deps=[(dep, 1)])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(await impact_of_change(entity_id="model.jaffle_shop.orders"))
    assert result["total_count"] == 1
    assert result["dependents"][0]["name"] == "customers"
    assert result["dependents"][0]["hop"] == 1
    assert result["dependents"][0]["relationship"] == "semantic"


async def test_impact_of_change_merges_both_relationship_types():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    dep = _mock_entity("model.jaffle_shop.customers", "customers")
    # Same entity in both semantic and structural
    graph = _mock_graph(entity=entity, semantic_deps=[(dep, 1)], structural_deps=[dep])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(await impact_of_change(entity_id="model.jaffle_shop.orders"))
    assert result["total_count"] == 1
    assert "semantic" in result["dependents"][0]["relationship"]
    assert "structural" in result["dependents"][0]["relationship"]


async def test_impact_of_change_passes_change_type():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    graph = _mock_graph(entity=entity)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(
            await impact_of_change(entity_id="model.jaffle_shop.orders", change_type="rename")
        )
    assert result["change_type"] == "rename"


# ── consumers ────────────────────────────────────────────────────────────────


async def test_consumers_entity_not_found():
    graph = _mock_graph(entity=None)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import consumers
        result = json.loads(await consumers(entity_id="model.jaffle_shop.missing"))
    assert "error" in result


async def test_consumers_returns_structural_dependents():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    dep = _mock_entity("model.jaffle_shop.reports", "reports")
    graph = _mock_graph(entity=entity, structural_deps=[dep])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import consumers
        result = json.loads(await consumers(entity_id="model.jaffle_shop.orders"))
    assert result["total_count"] == 1
    assert result["consumers"][0]["name"] == "reports"
    assert result["consumers"][0]["entity_id"] == "model.jaffle_shop.reports"


async def test_consumers_empty():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    graph = _mock_graph(entity=entity)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import consumers
        result = json.loads(await consumers(entity_id="model.jaffle_shop.orders"))
    assert result["total_count"] == 0
    assert result["consumers"] == []


# ── definition_history ────────────────────────────────────────────────────────


async def test_definition_history_entity_not_found():
    graph = _mock_graph(entity=None)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import definition_history
        result = json.loads(await definition_history(entity_id="model.jaffle_shop.missing"))
    assert "error" in result


async def test_definition_history_no_definitions():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    graph = _mock_graph(entity=entity, history=[])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import definition_history
        result = json.loads(await definition_history(entity_id="model.jaffle_shop.orders"))
    assert result["total_versions"] == 0
    assert result["history"] == []


async def test_definition_history_returns_all_versions():
    from puxti.models import Definition

    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    v1 = Definition(
        entity_id="model.jaffle_shop.orders", description="First definition.",
        version=1, created_by="llm_inferred",
    )
    v2 = Definition(
        entity_id="model.jaffle_shop.orders", description="Updated definition.",
        version=2, created_by="user_created",
    )
    graph = _mock_graph(entity=entity, history=[v1, v2])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import definition_history
        result = json.loads(await definition_history(entity_id="model.jaffle_shop.orders"))
    assert result["total_versions"] == 2
    assert result["history"][0]["version"] == 1
    assert result["history"][0]["description"] == "First definition."
    assert result["history"][1]["version"] == 2
    assert result["history"][1]["created_by"] == "user_created"


# ── describe_entity ───────────────────────────────────────────────────────────


async def test_describe_entity_not_found():
    graph = _mock_graph(entity=None)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="model.jaffle_shop.missing"))
    assert "error" in result


async def test_describe_entity_no_definition():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    graph = _mock_graph(entity=entity, definition=None, edges=[])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="model.jaffle_shop.orders"))
    assert result["name"] == "orders"
    assert result["definition"] is None
    assert result["semantic_edges"] == []


async def test_describe_entity_with_definition_and_edges():
    from puxti.models import Definition, EdgeType, SemanticEdge

    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    definition = Definition(
        entity_id="model.jaffle_shop.orders",
        description="One row per settled order.",
        version=1,
        created_by="llm_inferred",
    )
    edge = SemanticEdge(
        from_entity_id="model.jaffle_shop.customers",
        to_entity_id="model.jaffle_shop.orders",
        type=EdgeType.DERIVED_FROM,
        description="customers derived from orders",
        created_by="llm_inferred",
    )
    graph = _mock_graph(entity=entity, definition=definition, edges=[edge])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="model.jaffle_shop.orders"))

    assert result["name"] == "orders"
    assert result["definition"]["description"] == "One row per settled order."
    assert result["definition"]["version"] == 1
    # created_at is returned so an agent can cite freshness in one call (provenance footer).
    assert "created_at" in result["definition"]
    assert result["definition"]["created_at"]
    assert len(result["semantic_edges"]) == 1
    assert result["semantic_edges"][0]["direction"] == "incoming"
    assert result["semantic_edges"][0]["type"] == "derived_from"


async def test_describe_entity_outgoing_edge_direction():
    from puxti.models import EdgeType, SemanticEdge

    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    edge = SemanticEdge(
        from_entity_id="model.jaffle_shop.orders",
        to_entity_id="model.jaffle_shop.customers",
        type=EdgeType.FEEDS,
        description="orders feeds customers",
        created_by="llm_inferred",
    )
    graph = _mock_graph(entity=entity, edges=[edge])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="model.jaffle_shop.orders"))
    assert result["semantic_edges"][0]["direction"] == "outgoing"


# ── proposed metrics are not reported as facts ────────────────────────────────

async def test_describe_entity_proposed_is_flagged_not_bound():
    from puxti.models import Definition

    entity = _mock_entity("metric.proposed.nrr", "nrr", etype="metric",
                          status=EntityStatus.PROPOSED)
    definition = Definition(
        entity_id="metric.proposed.nrr",
        description="Net revenue retention, net of churn.",
        version=1,
        created_by="user_created",
    )
    graph = _mock_graph(entity=entity, definition=definition, edges=[])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="metric.proposed.nrr"))
    assert result["bound"] is False
    assert result["status"] == "proposed"
    assert "Do NOT report a value" in result["note"]
    # The definition is still returned — as intent, not as a fact.
    assert result["definition"]["description"] == "Net revenue retention, net of churn."


async def test_impact_of_change_proposed_returns_marker():
    entity = _mock_entity("metric.proposed.nrr", "nrr", etype="metric",
                          status=EntityStatus.PROPOSED)
    graph = _mock_graph(entity=entity)
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change
        result = json.loads(await impact_of_change(entity_id="metric.proposed.nrr"))
    assert result["proposed"] is True
    assert result["dependents"] == []


# ── search_entities ───────────────────────────────────────────────────────────


async def _search_graph():
    """A real in-memory graph, so the tool is exercised against actual SQL."""
    from pathlib import Path

    from puxti.core.graph import KnowledgeGraph
    from puxti.models import Definition, Entity, EntityType

    graph = KnowledgeGraph(db_path=Path(":memory:"))
    await graph.connect()
    for name in ("orders", "stg_orders", "customers"):
        await graph.upsert_entity(
            Entity(id=f"model.jaffle_shop.{name}", name=name, type=EntityType.MODEL,
                   source_connector="dbt", project="jaffle_shop")
        )
    await graph.upsert_entity(
        Entity(id="metric.jaffle_shop.average_order_value", name="average_order_value",
               type=EntityType.METRIC, source_connector="user", project="jaffle_shop",
               status=EntityStatus.PROPOSED)
    )
    await graph.upsert_definition(
        Definition(entity_id="metric.jaffle_shop.average_order_value", version=1,
                   created_by="user_created", description="\nRevenue per order.\nExcludes refunds.")
    )
    return graph


async def test_search_entities_returns_metric_with_first_definition_line():
    graph = await _search_graph()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import search_entities
        result = json.loads(await search_entities(query="average order"))
    await graph.close()
    assert result["total_count"] == 1
    hit = result["results"][0]
    assert hit == {
        "entity_id": "metric.jaffle_shop.average_order_value",
        "name": "average_order_value",
        "type": "metric",
        "project": "jaffle_shop",
        "status": "proposed",
        "definition": "Revenue per order.",
    }


async def test_search_entities_type_filter_ranks_exact_name_first():
    graph = await _search_graph()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import search_entities
        result = json.loads(await search_entities(query="orders", type="model"))
    await graph.close()
    assert result["type"] == "model"
    assert [r["entity_id"] for r in result["results"]] == [
        "model.jaffle_shop.orders", "model.jaffle_shop.stg_orders",
    ]
    assert result["results"][0]["definition"] is None


async def test_search_entities_unknown_type_is_an_error():
    graph = _mock_graph()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import search_entities
        result = json.loads(await search_entities(query="orders", type="widget"))
    assert "widget" in result["error"]
    assert "metric" in result["error"]
    graph.search_entities.assert_not_called()


async def test_search_entities_clamps_limit():
    graph = _mock_graph()
    graph.search_entities = AsyncMock(return_value=[])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import search_entities
        await search_entities(query="orders", limit=10_000)
        await search_entities(query="orders", limit=0)
    # The tool asks for one row beyond the clamped limit to detect truncation.
    limits = [c.kwargs["limit"] for c in graph.search_entities.call_args_list]
    assert limits == [101, 2]


async def test_search_entities_flags_truncated_results():
    graph = await _search_graph()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import search_entities
        cut = json.loads(await search_entities(query="jaffle_shop", limit=2))
        full = json.loads(await search_entities(query="jaffle_shop", limit=4))
    await graph.close()
    assert cut["total_count"] == 2
    assert cut["truncated"] is True
    assert full["total_count"] == 4
    assert full["truncated"] is False


# ── not-found message ─────────────────────────────────────────────────────────


async def test_not_found_on_empty_graph_says_run_scan():
    from pathlib import Path

    from puxti.core.graph import KnowledgeGraph

    graph = KnowledgeGraph(db_path=Path(":memory:"))
    await graph.connect()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import describe_entity
        result = json.loads(await describe_entity(entity_id="metric.jaffle_shop.aov"))
    await graph.close()
    assert "empty" in result["error"]
    assert "puxti scan" in result["error"]


async def test_not_found_on_populated_graph_points_at_search():
    graph = await _search_graph()
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import (
            consumers,
            definition_history,
            describe_entity,
            impact_of_change,
        )
        results = [
            json.loads(await tool(entity_id="metric.average_order_value"))
            for tool in (describe_entity, definition_history, impact_of_change, consumers)
        ]
    await graph.close()
    for result in results:
        assert "search_entities" in result["error"]
        assert "puxti scan" not in result["error"]


async def test_impact_of_change_reports_structural_hop_depth():
    entity = _mock_entity("model.jaffle_shop.orders", "orders")
    dashboard = _mock_entity("dashboard.bi.sales", "sales")
    graph = _mock_graph(entity=entity)
    graph.get_structural_dependents_with_depth = AsyncMock(return_value=[(dashboard, 3)])
    with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
        from puxti.mcp_server import impact_of_change

        result = json.loads(await impact_of_change(entity_id="model.jaffle_shop.orders"))
    assert result["dependents"][0]["hop"] == 3
    assert result["dependents"][0]["relationship"] == "structural"


async def test_validate_bi_specs_reads_the_workspace(tmp_path, monkeypatch):
    from puxti.mcp_server import validate_bi_specs
    from tests.core.test_bi_validate import CHART, _project

    project = _project(tmp_path, specs={"bi/chart.yml": CHART.replace("orders", "nope", 1)})
    (tmp_path / ".puxti.yml").write_text(
        "version: 1\nconnectors:\n  dbt:\n    project_dir: shop\n  bi:\n    project_dir: shop\n"
    )
    monkeypatch.chdir(tmp_path)
    result = json.loads(await validate_bi_specs())
    assert result["ok"] is False
    assert result["findings"][0]["path"] == str(Path("shop/bi/chart.yml"))
    assert project.exists()


async def test_validate_bi_specs_reports_a_broken_workspace_file(tmp_path, monkeypatch):
    from puxti.mcp_server import validate_bi_specs

    (tmp_path / ".puxti.yml").write_text("version: 7\n")
    monkeypatch.chdir(tmp_path)
    result = json.loads(await validate_bi_specs())
    assert result["ok"] is False and result["errors"] == 1
    assert result["findings"][0]["path"] == ".puxti.yml"
    assert "invalid .puxti.yml" in result["findings"][0]["message"]


# ── staleness (scanned_at / stale) ────────────────────────────────────────────


async def _scanned_workspace(tmp_path, monkeypatch, scanned_from=None):
    """A dbt project configured in .puxti.yml, and a real SQLite graph holding
    one entity and the scan run a completed `puxti scan` would have recorded.
    With `scanned_from`, that scan ran in another checkout of the same files."""
    from puxti.connectors.registry import build_configured_connectors
    from puxti.core.graph import SqliteKnowledgeGraph
    from puxti.core.staleness import fingerprint_all
    from puxti.models import Entity, EntityType, ScanRun
    from puxti.workspace import load_workspace
    from tests.core.test_staleness import MANIFEST, _dbt_project

    project = _dbt_project(tmp_path)
    (tmp_path / ".puxti.yml").write_text("version: 1\nconnectors:\n  dbt:\n    project_dir: shop\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("puxti.mcp_server.settings.dbt_project_dir", "")

    graph = SqliteKnowledgeGraph(tmp_path / "graph.db")
    await graph.connect()
    await graph.upsert_entity(Entity(
        id="model.shop.orders", name="orders", type=EntityType.MODEL,
        source_connector="dbt", project="shop",
    ))
    scan_connectors = build_configured_connectors(load_workspace())
    if scanned_from is not None:
        import shutil

        shutil.copytree(project, scanned_from)
        scan_connectors = build_configured_connectors(
            load_workspace(), dbt_project_dir=str(scanned_from)
        )
    for connector, fp in fingerprint_all(scan_connectors):
        await graph.record_scan_run(ScanRun(
            connector=connector.name, source=fp.source, project="shop", fingerprint=fp.digest,
        ))
    return graph, project, copy.deepcopy(MANIFEST)


async def _every_tool_response():
    from puxti.mcp_server import (
        consumers,
        definition_history,
        describe_entity,
        impact_of_change,
        search_entities,
    )

    eid = "model.shop.orders"
    return [
        json.loads(r) for r in (
            await search_entities("orders"),
            await impact_of_change(eid),
            await consumers(eid),
            await definition_history(eid),
            await describe_entity(eid),
            await describe_entity("model.shop.missing"),
        )
    ]


async def test_every_graph_tool_flips_stale_when_the_manifest_changes(tmp_path, monkeypatch):
    graph, project, manifest = await _scanned_workspace(tmp_path, monkeypatch)
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            fresh = await _every_tool_response()
            manifest["nodes"]["model.shop.orders"]["columns"] = {"id": {"name": "id"}}
            (project / "target" / "manifest.json").write_text(json.dumps(manifest))
            stale = await _every_tool_response()
    finally:
        await graph.close()

    for response in fresh:
        assert response["stale"] is False, response
        assert response["scanned_at"] is not None
        assert response["graph"] == "local"
    for before, after in zip(fresh, stale):
        assert after["stale"] is True, after
        # The last completed scan is still the one before the edit.
        assert after["scanned_at"] == before["scanned_at"]


async def test_stale_is_null_without_configured_connectors(tmp_path, monkeypatch):
    from puxti.mcp_server import search_entities

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("puxti.mcp_server.settings.dbt_project_dir", "")
    graph = await _search_graph()
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            result = json.loads(await search_entities("orders"))
        assert result["stale"] is None
        assert result["scanned_at"] is None
    finally:
        await graph.close()


async def test_stale_is_null_with_a_broken_workspace_file(tmp_path, monkeypatch):
    from puxti.mcp_server import search_entities

    (tmp_path / ".puxti.yml").write_text("version: [")
    monkeypatch.chdir(tmp_path)
    graph = await _search_graph()
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            result = json.loads(await search_entities("orders"))
        assert result["stale"] is None
        assert "results" in result
    finally:
        await graph.close()


async def test_a_scan_from_another_checkout_counts_when_the_files_match(tmp_path, monkeypatch):
    # A shared graph scanned in CI, or another worktree's scan: same files.
    from puxti.mcp_server import describe_entity

    graph, project, manifest = await _scanned_workspace(
        tmp_path / "dev", monkeypatch, scanned_from=tmp_path / "ci" / "shop"
    )
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            fresh = json.loads(await describe_entity("model.shop.orders"))
            (project / "models" / "orders.sql").write_text("select 2 as order_id")
            stale = json.loads(await describe_entity("model.shop.orders"))
    finally:
        await graph.close()
    assert fresh["stale"] is False
    assert fresh["scanned_at"] is not None
    assert stale["stale"] is True


async def test_an_unbuilt_manifest_cannot_be_compared(tmp_path, monkeypatch):
    from puxti.mcp_server import describe_entity

    graph, project, _ = await _scanned_workspace(tmp_path, monkeypatch)
    (project / "target" / "manifest.json").unlink()
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            result = json.loads(await describe_entity("model.shop.orders"))
    finally:
        await graph.close()
    assert result["stale"] is None
    assert result["scanned_at"] is None
    assert result["name"] == "orders"


async def test_a_failing_staleness_check_never_fails_the_tool(tmp_path, monkeypatch):
    from puxti.mcp_server import search_entities

    monkeypatch.chdir(tmp_path)
    graph = await _search_graph()
    try:
        with (
            patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)),
            patch("puxti.mcp_server.load_workspace", side_effect=PermissionError(".puxti.yml")),
        ):
            result = json.loads(await search_entities("orders"))
        assert result["stale"] is None
        assert result["total_count"] >= 1
    finally:
        await graph.close()


async def test_an_unknown_type_is_answered_without_the_graph():
    from puxti.mcp_server import search_entities

    connect = AsyncMock(side_effect=ConnectionError("database down"))
    with patch("puxti.mcp_server._graph_connect", new=connect):
        result = json.loads(await search_entities("orders", type="tabel"))
    assert "Valid types" in result["error"]
    connect.assert_not_called()


async def test_a_postgres_graph_is_reported_as_shared():
    from puxti.core.graph_postgres import PostgresKnowledgeGraph
    from puxti.mcp_server import _respond

    graph = PostgresKnowledgeGraph("postgresql://u:p@h:5432/db")
    with patch("puxti.mcp_server.load_workspace", side_effect=ValueError("none")):
        result = json.loads(await _respond(graph, {}))
    assert result["graph"] == "shared"


async def test_an_empty_shared_graph_does_not_suggest_a_scan():
    # A scan from a branch would write the branch into the team's graph.
    from puxti.mcp_server import describe_entity

    graph = _mock_graph(entity=None)
    graph.has_entities = AsyncMock(return_value=False)
    with (
        patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)),
        patch("puxti.mcp_server.graph_kind", return_value="shared"),
    ):
        result = json.loads(await describe_entity("model.shop.orders"))
    assert "puxti scan" not in result["error"]
    assert "base branch" in result["error"]


# ── the scanned commit and the base branch (#108) ─────────────────────────────

_PROVENANCE = ("scanned_commit", "scanned_branch", "base_branch", "base_moved")


async def _rescan_at(graph, commit, branch="main"):
    """Record the scan run again, as a scan of `commit` would."""
    from puxti.connectors.registry import build_configured_connectors
    from puxti.core.staleness import fingerprint_all
    from puxti.models import ScanRun
    from puxti.workspace import load_workspace

    for connector, fp in fingerprint_all(build_configured_connectors(load_workspace())):
        await graph.record_scan_run(ScanRun(
            connector=connector.name, source=fp.source, project="shop", fingerprint=fp.digest,
            inputs_digest=fp.inputs_digest, settings_digest=fp.settings_digest,
            puxti_version=fp.puxti_version, git_commit=commit, git_branch=branch,
        ))


async def test_every_graph_tool_reports_the_scanned_commit(tmp_path, monkeypatch):
    graph, _, _ = await _scanned_workspace(tmp_path, monkeypatch)
    try:
        with patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)):
            before = await _every_tool_response()
            await _rescan_at(graph, "a" * 40)
            after = await _every_tool_response()
    finally:
        await graph.close()
    for response in before:
        assert {k: response[k] for k in _PROVENANCE} == dict.fromkeys(_PROVENANCE), response
    for response in after:
        assert response["scanned_commit"] == "a" * 40
        assert response["scanned_branch"] == "main"
        # A local graph is compared with the files, not with a base branch.
        assert (response["base_branch"], response["base_moved"]) == (None, None)


async def _shared_repo_workspace(tmp_path, monkeypatch):
    from tests.core.test_git_state import init_repo

    graph, project, _ = await _scanned_workspace(tmp_path, monkeypatch)
    (tmp_path / ".gitignore").write_text("graph.db*\nshop/target/\n")
    scanned = init_repo(tmp_path)
    await _rescan_at(graph, scanned)
    return graph, project, scanned


async def test_a_shared_graph_says_when_the_base_branch_moved_past_it(tmp_path, monkeypatch):
    from puxti.mcp_server import describe_entity
    from tests.core.test_git_state import commit_all, git

    graph, project, scanned = await _shared_repo_workspace(tmp_path, monkeypatch)
    try:
        with (
            patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)),
            patch("puxti.mcp_server.graph_kind", return_value="shared"),
        ):
            git(tmp_path, "update-ref", "refs/remotes/origin/main", scanned)
            at_base = json.loads(await describe_entity("model.shop.orders"))
            # Someone merges to main; CI has not rescanned.
            (project / "models" / "orders.sql").write_text("select 2 as order_id")
            git(tmp_path, "update-ref", "refs/remotes/origin/main", commit_all(tmp_path))
            moved = json.loads(await describe_entity("model.shop.orders"))
    finally:
        await graph.close()
    assert (at_base["scanned_commit"], at_base["base_branch"]) == (scanned, "main")
    assert at_base["base_moved"] is False
    assert at_base["stale"] is False
    assert moved["base_moved"] is True
    assert moved["stale"] is True


async def test_a_branch_that_differs_from_an_unmoved_base(tmp_path, monkeypatch):
    # "Your branch differs from the graph": stale, but main has not moved.
    from puxti.mcp_server import describe_entity
    from tests.core.test_git_state import git

    graph, project, scanned = await _shared_repo_workspace(tmp_path, monkeypatch)
    git(tmp_path, "update-ref", "refs/remotes/origin/main", scanned)
    git(tmp_path, "checkout", "-q", "-b", "feature")
    (project / "models" / "orders.sql").write_text("select 3 as order_id")
    try:
        with (
            patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)),
            patch("puxti.mcp_server.graph_kind", return_value="shared"),
        ):
            result = json.loads(await describe_entity("model.shop.orders"))
    finally:
        await graph.close()
    assert result["stale"] is True
    assert result["base_moved"] is False
    assert result["scanned_branch"] == "main"


async def test_a_git_failure_leaves_base_moved_null(tmp_path, monkeypatch):
    from puxti.mcp_server import describe_entity

    graph, _, scanned = await _shared_repo_workspace(tmp_path, monkeypatch)
    try:
        with (
            patch("puxti.mcp_server._graph_connect", new=AsyncMock(return_value=graph)),
            patch("puxti.mcp_server.graph_kind", return_value="shared"),
            patch("puxti.core.git_state.subprocess.run", side_effect=OSError("no git")),
        ):
            result = json.loads(await describe_entity("model.shop.orders"))
    finally:
        await graph.close()
    assert result["name"] == "orders"
    assert result["scanned_commit"] == scanned
    assert result["base_moved"] is None
