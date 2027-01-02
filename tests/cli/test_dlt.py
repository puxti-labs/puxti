"""dlt end to end: scan, impact and capture with real connectors and a real
SQLite graph. Only the LLM is mocked."""

import json
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from puxti.cli import app
from puxti.core.graph import SqliteKnowledgeGraph
from puxti.core.scanner import SemanticScanner
from tests.cli._helpers import plain, runner

FIXTURE = Path(__file__).parent.parent / "fixtures" / "dlt_shop"
COLUMN = "table.dlt.shop.orders.amount"


class Shop:
    def __init__(self, root):
        self.root = root
        self.db = root / "graph.db"
        self.capture_backend = MagicMock()
        self.configure("dataset_name: raw_shop")

    def configure(self, extra=""):
        (self.root / ".puxti.yml").write_text(
            f"version: 1\nconnectors:\n  dbt:\n    project_dir: {self.root}/dbt\n"
            f"  dlt:\n    project_dir: {self.root}\n    {extra}\n"
        )

    def run(self, *args, **kwargs):
        def graph(*_a, **_k):
            return SqliteKnowledgeGraph(self.db)

        with (
            patch("puxti.cli.scan.KnowledgeGraph", side_effect=graph),
            patch("puxti.cli.impact.KnowledgeGraph", side_effect=graph),
            patch("puxti.cli.capture.KnowledgeGraph", side_effect=graph),
            patch("puxti.cli.scan.SemanticScanner",
                  side_effect=lambda: SemanticScanner(backend=MagicMock())),
            patch.object(SemanticScanner, "_auto_definitions", AsyncMock(return_value={})),
            patch("puxti.core.capture.get_backend", return_value=self.capture_backend),
        ):
            result = runner.invoke(app, list(args), **kwargs)
        return result, " ".join(plain(result.output).split())

    def impact(self, entity):
        result, _ = self.run("impact", entity, "--json")
        assert result.exit_code == 0, result.output
        return {d["entity_id"] for d in json.loads(plain(result.output))["dependents"]}

    def rows(self, sql):
        with sqlite3.connect(self.db) as db:
            return db.execute(sql).fetchall()


@pytest.fixture
def shop(tmp_path, monkeypatch):
    shutil.copytree(FIXTURE, tmp_path / "shop")
    monkeypatch.chdir(tmp_path / "shop")
    return Shop(tmp_path / "shop")


def test_scan_links_source_to_dlt_table_and_reports_the_rest(shop):
    result, out = shop.run("scan")
    assert result.exit_code == 0, result.output
    assert "Linked 1 dbt source(s) to dlt tables" in out
    assert "1 dlt table(s) read by no dbt source" in out
    assert shop.rows("SELECT from_id, to_id FROM lineage_edges WHERE from_id LIKE 'source.%'") == [
        ("source.shop.raw.shop_orders", "table.dlt.shop.orders")
    ]


def test_scan_without_dataset_name_says_why_nothing_is_linked(shop):
    shop.configure()
    result, out = shop.run("scan")
    assert result.exit_code == 0, result.output
    assert "No dataset is set for dlt schema(s) `shop`" in out
    assert not shop.rows("SELECT 1 FROM lineage_edges WHERE from_id LIKE 'source.%'")


def test_scan_dry_run_writes_nothing(shop):
    estimate = {
        "models": 0, "entities_total": 0, "tokens_exact": True, "estimated_cost_usd": 0.0,
        "def_input_tokens": 0, "def_est_output_tokens": 0, "edges_input_tokens": 0,
        "edges_est_output_tokens": 0, "total_input_tokens": 0, "total_est_output_tokens": 0,
    }
    with patch.object(SemanticScanner, "estimate_scan_cost", AsyncMock(return_value=estimate)):
        result, _ = shop.run("scan", "--dry-run")
    assert result.exit_code == 0, result.output
    assert not shop.db.exists()


def test_if_changed_rescans_on_schema_edit(shop):
    shop.run("scan")
    assert "No changes since the last scan" in shop.run("scan", "--if-changed")[1]
    path = shop.root / "schemas" / "shop.schema.yaml"
    path.write_text(path.read_text().replace("sku:", "sku_code:"))
    assert "dlt: files changed" in shop.run("scan", "--if-changed")[1]


def test_impact_reaches_models_through_the_source(shop):
    shop.run("scan")
    expected = {"source.shop.raw.shop_orders", "model.shop.stg_orders",
                "table.dlt.shop.orders__items"}
    assert shop.impact("table.dlt.shop.orders") == expected
    assert shop.impact(COLUMN) == expected


def test_impact_never_falls_back_to_a_model_with_the_same_name(shop):
    """dbt has an `orders` model that order_report reads; neither touches dlt's orders."""
    shop.configure()
    shop.run("scan")
    assert shop.impact("table.dlt.shop.orders") == {"table.dlt.shop.orders__items"}
    assert shop.impact("table.dlt.shop.orders__items.sku") == set()


def _capture(shop, *extra, entity=COLUMN, token="t", repo=("--repo", "acme/data"),
             exit_code=0, **kwargs):
    shop.capture_backend.input_cost_per_mtok = None
    shop.capture_backend.output_cost_per_mtok = None
    shop.capture_backend.count_input_tokens = AsyncMock(
        return_value=MagicMock(tokens=1, exact=True)
    )
    # The LLM names the unrelated model, as it may: the prompt lists every ID.
    shop.capture_backend.complete = AsyncMock(return_value=MagicMock(truncated=False, text=json.dumps({
        "enriched_description": "amount is now total",
        "affected_entity_ids": ["model.shop.orders", "model.shop.order_report"],
        "reasoning": "r", "suggested_semantic_edges": [],
    })))
    github = MagicMock()
    github.health_check = AsyncMock(return_value=True)
    github.open_pr = AsyncMock()
    with (
        patch("puxti.cli.capture.GitHubConnector", return_value=github),
        patch("puxti.cli.capture.settings", MagicMock(github_token=token, dbt_project_dir=None)),
    ):
        result, out = shop.run(
            "capture", "--entity", entity, "--before", "amount", "--after", "total",
            "--description", "renamed upstream", *repo, *extra, **kwargs,
        )
    github.open_pr.assert_not_called()
    assert result.exit_code == exit_code, result.output
    return out


def test_capture_dry_run_lists_readers_only(shop):
    shop.run("scan")
    out = _capture(shop, "--dry-run")
    assert "model.shop.stg_orders: reads a table dlt loads" in out
    assert "(reads source.shop.raw.shop_orders)" in out
    assert "model.shop.order_report:" not in out
    assert "No PR opened" in out
    assert shop.rows("SELECT count(*) FROM definitions") == [(0,)]


def test_capture_saves_the_definition_but_opens_no_pr(shop):
    shop.run("scan")
    out = _capture(shop, input="y\n")
    assert "model.shop.stg_orders: reads a table dlt loads" in out
    assert shop.rows("SELECT entity_id FROM definitions") == [(COLUMN,)]


def test_capture_without_readers_says_so(shop):
    shop.run("scan")
    out = _capture(shop, "--dry-run", entity="table.dlt.shop.orders__items.sku")
    assert "Nothing in the Knowledge Graph reads this dlt table" in out


def test_capture_on_the_same_named_dbt_model_still_propagates(shop):
    shop.run("scan")
    out = _capture(shop, "--dry-run", entity="model.shop.orders.amount")
    assert "models/orders.sql" in out


def test_proposed_metric_ignores_dlt_tables(shop):
    """A dlt table shares a name with what reads it; it must not make that ambiguous."""
    from puxti.cli.scan import _reconcile_proposed
    from puxti.models import Entity, EntityType

    def entity(id_, connector, type_=EntityType.TABLE):
        return Entity(id=id_, name="sales", type=type_, source_connector=connector)

    graph = MagicMock()
    graph.get_proposed_entities = AsyncMock(
        return_value=[entity("metric.shop.sales", "proposed", EntityType.METRIC)]
    )
    graph.get_reconcile_candidates = AsyncMock(return_value=[
        entity("source.shop.raw.sales", "dbt"), entity("table.dlt.shop.sales", "dlt"),
    ])
    graph.bind_entity = AsyncMock()
    import asyncio
    with patch("puxti.cli.scan.console") as console:
        console.input.return_value = "y"
        asyncio.run(_reconcile_proposed(graph, interactive=False))
    graph.bind_entity.assert_awaited_once_with("metric.shop.sales", "source.shop.raw.sales")


def test_parse_entity_id():
    from puxti.cli._shared import _parse_entity_id
    from puxti.models import EntityType

    for entity_id in ("table.dlt.shop.orders", COLUMN):
        assert _parse_entity_id(entity_id) == (EntityType.TABLE, "dlt", "dlt")


def _add_nested_source(shop):
    path = shop.root / "dbt" / "target" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["sources"]["source.shop.raw.items"] = {
        "name": "items", "source_name": "raw", "identifier": "orders__items",
        "schema": "raw_shop", "database": "dev",
    }
    manifest["nodes"]["model.shop.stg_items"] = {
        "resource_type": "model", "name": "stg_items", "columns": {},
        "original_file_path": "models/stg_items.sql",
        "depends_on": {"nodes": ["source.shop.raw.items"]},
    }
    path.write_text(json.dumps(manifest))


def test_capture_on_a_table_reaches_readers_of_nested_tables(shop):
    _add_nested_source(shop)
    shop.run("scan")
    assert "model.shop.stg_items:" in _capture(
        shop, "--dry-run", entity="table.dlt.shop.orders"
    )
    assert "model.shop.stg_items:" not in _capture(shop, "--dry-run")


def test_capture_needs_no_repo_token_or_dbt_project(shop):
    shop.run("scan")
    (shop.root / ".puxti.yml").write_text("version: 1\n")
    out = _capture(shop, token=None, repo=(), input="y\n")
    assert "model.shop.stg_orders: reads a table dlt loads" in out
    assert shop.rows("SELECT entity_id FROM definitions") == [(COLUMN,)]


@pytest.mark.parametrize("dataset", [
    "dataset_name: other", "dataset_name: {shop: other}", "dataset_name: {crm: raw_shop}", "",
])
def test_rescan_drops_links_a_config_fix_made_wrong(shop, dataset):
    shop.run("scan")
    shop.configure(dataset)
    assert "Linked 0 dbt source(s)" in shop.run("scan")[1]
    assert shop.impact("table.dlt.shop.orders") == {"table.dlt.shop.orders__items"}


def _add_view(shop, table):
    (shop.root / "views").mkdir()
    (shop.root / "views" / "v.sql").write_text(
        f"create view public.v as select id from raw_shop.{table};"
    )
    with (shop.root / ".puxti.yml").open("a") as f:
        f.write(f"  sql_views:\n    project_dir: {shop.root}\n    views_dir: views\n")


@pytest.mark.parametrize("table", ["orders", "orders__items"])
def test_sql_view_on_a_dlt_table(shop, table):
    """`orders` has a dbt source, `orders__items` has none."""
    _add_view(shop, table)
    out = shop.run("scan")[1]
    assert "not owned by any configured connector" not in out
    entity = f"table.dlt.shop.{table}"
    assert "view.public.v" in shop.impact(entity)
    assert "view.public.v: reads a table dlt loads" in _capture(shop, "--dry-run", entity=entity)


def test_rescan_drops_a_view_link_too(shop):
    _add_view(shop, "orders__items")
    shop.run("scan")
    config = shop.root / ".puxti.yml"
    config.write_text(config.read_text().replace("raw_shop", "other"))
    shop.run("scan")
    assert shop.impact("table.dlt.shop.orders__items") == set()


def test_capture_on_an_unknown_table_stops_before_the_llm(shop):
    shop.run("scan")
    out = _capture(shop, entity="table.dlt.shop.ordres.amount", exit_code=1)
    assert "dlt table table.dlt.shop.ordres is not in the Knowledge Graph" in out
    assert "reads this dlt table" not in out
    assert "by model name" not in out
    shop.capture_backend.complete.assert_not_awaited()
    assert shop.rows("SELECT count(*) FROM definitions") == [(0,)]


def test_capture_on_an_unknown_column_lists_the_readers_of_its_table(shop):
    shop.run("scan")
    out = _capture(shop, "--dry-run", entity="table.dlt.shop.orders.amuont")
    assert "Column table.dlt.shop.orders.amuont is not in the Knowledge Graph" in out
    assert "by model name" not in out
    assert "model.shop.stg_orders: reads a table dlt loads" in out
