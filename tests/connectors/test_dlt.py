"""dlt connector — exported schemas as entities and lineage."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from puxti.connectors.dlt import DltConnector, dlt_entity_id
from puxti.connectors.registry import build_connector
from puxti.core.staleness import connector_fingerprint
from puxti.models import ChangeType, EntityType, SemanticChangeEvent
from puxti.workspace import ConnectorConfig, load_workspace

FIXTURE = Path(__file__).parent.parent / "fixtures" / "dlt_shop"


@pytest.fixture
def project(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "shop")
    return tmp_path / "shop"


def _connector(project, **config):
    return DltConnector({"project_dir": str(project), "dataset_name": "raw_shop", **config})


async def _by_id(connector):
    return {e.id: e for e in await connector.extract_entities()}


async def test_tables_and_columns_without_system_ones(project):
    entities = await _by_id(_connector(project))
    assert set(entities) == {
        "table.dlt.shop.orders",
        "table.dlt.shop.orders.id",
        "table.dlt.shop.orders.updated_at",
        "table.dlt.shop.orders.amount",
        "table.dlt.shop.orders.amount__v_text",
        "table.dlt.shop.orders__items",
        "table.dlt.shop.orders__items.sku",
    }
    assert entities["table.dlt.shop.orders"].type == EntityType.TABLE
    assert entities["table.dlt.shop.orders.id"].type == EntityType.COLUMN


async def test_metadata(project):
    entities = await _by_id(_connector(project))
    orders = entities["table.dlt.shop.orders"].metadata
    assert orders["schema_name"] == "shop"
    assert orders["dataset_name"] == "raw_shop"
    assert orders["write_disposition"] == "merge"
    assert orders["primary_key"] == ["id"]
    assert orders["merge_key"] == ["updated_at"]
    assert orders["resource"] == "orders_resource"
    # Nested tables take these from the root, where dlt records them.
    items = entities["table.dlt.shop.orders__items"].metadata
    assert (items["parent"], items["write_disposition"]) == ("orders", "merge")
    assert items["resource"] == "orders_resource"

    variant = entities["table.dlt.shop.orders.amount__v_text"].metadata
    assert (variant["variant"], variant["data_type"]) == (True, "text")
    column = entities["table.dlt.shop.orders.id"].metadata
    assert (column["variant"], column["nullable"]) == (False, False)


async def test_include_system_tables(project):
    entities = await _by_id(_connector(project, include_system_tables=True))
    assert "table.dlt.shop._dlt_loads.load_id" in entities
    assert "table.dlt.shop.orders._dlt_id" in entities


async def test_nested_lineage(project):
    edges = await _connector(project).extract_lineage()
    assert [(e.from_entity_id, e.to_entity_id) for e in edges] == [
        ("table.dlt.shop.orders__items", "table.dlt.shop.orders")
    ]


async def test_unknown_or_cyclic_parent_does_not_break(project):
    (project / "schemas" / "shop.schema.yaml").write_text(yaml.safe_dump({
        "name": "shop",
        "tables": {
            "a": {"parent": "b", "columns": {}},
            "b": {"parent": "a", "columns": None},
            "c": {"parent": "gone"},
        },
    }))
    connector = _connector(project)
    assert len(await connector.extract_entities()) == 3
    assert len(await connector.extract_lineage()) == 2


async def test_json_schema(project):
    path = project / "schemas" / "shop.schema.yaml"
    (project / "schemas" / "shop.schema.json").write_text(
        json.dumps(yaml.safe_load(path.read_text()))
    )
    path.unlink()
    assert "table.dlt.shop.orders" in await _by_id(_connector(project))


async def test_dots_in_names_stay_one_segment():
    assert dlt_entity_id("shop", "a.b", "c.d") == "table.dlt.shop.a%2Eb.c%2Ed"


async def test_bad_files_are_skipped_and_other_files_never_read(project):
    schemas = project / "schemas"
    (schemas / "broken.schema.yaml").write_text("tables: [")
    (schemas / "list.schema.json").write_text("[]")
    (schemas / "odd.schema.yaml").write_text("name: odd\ntables: {t: {columns: [a]}}")
    (schemas / "secrets.toml").write_text("password = 'x'")
    (schemas / "import").mkdir()
    (schemas / "import" / "other.schema.yaml").write_text("name: other\ntables: {t: {}}")
    connector = _connector(project)
    assert {e.metadata["schema_name"] for e in await connector.extract_entities()
            if e.type == EntityType.TABLE} == {"shop"}
    assert await connector.health_check()


async def test_same_schema_in_two_files_is_read_once(project):
    shutil.copy(project / "schemas/shop.schema.yaml", project / "schemas/copy.schema.yaml")
    assert len(await _connector(project).extract_entities()) == 7


async def test_nothing_readable(project):
    (project / "schemas" / "shop.schema.yaml").write_text("just text")
    connector = _connector(project)
    assert not await connector.health_check()
    with pytest.raises(FileNotFoundError, match="schemas/export"):
        await connector.extract_entities()
    missing = _connector(project, schemas_dir="nope")
    assert not await missing.health_check()
    assert missing.source_fingerprint() is None
    assert missing.find_model_path("table.dlt.shop.orders") is None


def test_fingerprint_follows_schema_files_only(project):
    def digest():
        return _connector(project).source_fingerprint().digest

    first = digest()
    (project / "schemas" / "notes.txt").write_text("x")
    assert digest() == first
    path = project / "schemas" / "shop.schema.yaml"
    path.write_text(path.read_text().replace("sku:", "sku_code:"))
    edited = digest()
    assert edited != first
    (project / "schemas" / "new.schema.json").write_text("{}")
    assert digest() != edited


def test_fingerprint_settings(project):
    def digest(**config):
        c = _connector(project, **config)
        return connector_fingerprint(c, [c]).digest

    assert digest(dataset_name="other") != digest()
    assert digest(schemas_dir=str(project / "schemas")) == digest(schemas_dir="schemas")


def test_find_model_path(project):
    connector = _connector(project)
    assert connector.find_model_path("table.dlt.shop.orders") == "schemas/shop.schema.yaml"
    assert connector.find_model_path("table.dlt.shop.orders.id") == "schemas/shop.schema.yaml"
    assert connector.find_model_path("table.dlt.shop.nope") is None
    assert connector.find_model_path("model.shop.orders") is None


async def test_generates_no_changes(project):
    event = SemanticChangeEvent(
        change_event_id="e", entity_id="table.dlt.shop.orders.amount",
        change_type=ChangeType.STRUCTURAL, semantic_context="", reasoning="",
        affected_entity_ids=["table.dlt.shop.orders"],
        change={"before": {"name": "amount"}, "after": {"name": "total"}},
    )
    assert await _connector(project).generate_changes(event) == ([], [])


def test_workspace_to_connector(tmp_path):
    (tmp_path / ".puxti.yml").write_text(
        "version: 1\nconnectors:\n  dlt:\n    project_dir: /etl\n"
        "    schemas_dir: schemas/export\n    dataset_name: raw\n    repo: acme/etl\n"
    )
    ws = load_workspace(tmp_path)
    assert ws.connector_repos() == [("acme/etl", "dlt")]
    connector = build_connector("dlt", ws.dlt)
    assert isinstance(connector, DltConnector)
    assert str(connector.schemas_dir) == "/etl/schemas/export"
    assert (connector.config["dataset_name"], connector.include_system) == ("raw", False)
    default = build_connector("dlt", ConnectorConfig(project_dir="/etl"))
    assert str(default.schemas_dir) == "/etl/schemas"


async def test_dataset_per_schema(project, caplog):
    (project / "schemas" / "crm.schema.yaml").write_text("name: crm\ntables: {customers: {}}")
    (project / "schemas" / "new.schema.yaml").write_text("name: new\ntables: {t: {}}")
    connector = _connector(project, dataset_name={"shop": "raw_shop", "crm": "raw_crm", "typo": "x"})
    datasets = {e.metadata["schema_name"]: e.metadata["dataset_name"]
                for e in await connector.extract_entities() if e.type == EntityType.TABLE}
    assert datasets == {"shop": "raw_shop", "crm": "raw_crm", "new": ""}
    assert "typo" in caplog.text


def test_dataset_name_types(project):
    with pytest.raises(ValueError, match="mapping"):
        _connector(project, dataset_name=["raw"])
    mixed = _connector(project, dataset_name={1: "a", "shop": 2})
    assert mixed.config["dataset_name"] == {"1": "a", "shop": "2"}
    assert connector_fingerprint(mixed, [mixed]) is not None


@pytest.mark.parametrize("parent", [[], {"a": 1}, 3])
async def test_schema_with_a_malformed_parent_is_skipped(project, caplog, parent):
    (project / "schemas" / "bad.schema.json").write_text(
        json.dumps({"name": "bad", "tables": {"t": {"parent": parent}}})
    )
    connector = _connector(project)
    assert len(await connector.extract_entities()) == 7
    assert "parent of table 't'" in caplog.text
    (project / "schemas" / "shop.schema.yaml").unlink()
    assert not await _connector(project).health_check()
