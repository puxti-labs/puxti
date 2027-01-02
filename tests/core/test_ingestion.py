"""Matching dlt tables to the dbt sources that read them."""

from puxti.core.ingestion import match_ingestion_sources
from puxti.core.resolution import build_reference_index
from puxti.models import Entity, EntityType


def _dlt(table, dataset="raw", schema="shop"):
    return Entity(id=f"table.dlt.{schema}.{table}", name=table, type=EntityType.TABLE,
                  source_connector="dlt", metadata={"dataset_name": dataset, "schema_name": schema})


def _source(name, schema="raw", database="dev", identifier=None, source="raw"):
    return Entity(id=f"source.shop.{source}.{name}", name=name, type=EntityType.TABLE,
                  source_connector="dbt",
                  metadata={"schema": schema, "database": database, "identifier": identifier})


def _pairs(match):
    return [(e.from_entity_id, e.to_entity_id) for e in match.edges]


def test_matches_on_dataset_and_table_ignoring_case():
    match = match_ingestion_sources([_dlt("orders"), _source("ORDERS", schema="RAW")])
    assert _pairs(match) == [("source.shop.raw.ORDERS", "table.dlt.shop.orders")]
    assert match.unmatched == []


def test_identifier_wins_over_source_name():
    entities = [_dlt("orders"), _dlt("sales"), _source("sales", identifier="orders")]
    match = match_ingestion_sources(entities)
    assert _pairs(match) == [("source.shop.raw.sales", "table.dlt.shop.orders")]
    assert match.unmatched == ["table.dlt.shop.sales"]


def test_other_dataset_or_similar_name_is_no_match():
    match = match_ingestion_sources([
        _dlt("orders"), _source("orders", schema="staging"), _source("order"),
    ])
    assert match.edges == []
    assert match.unmatched == ["table.dlt.shop.orders"]
    assert match.no_dataset == []


def test_no_dataset():
    match = match_ingestion_sources([_dlt("orders", dataset=""), _source("orders")])
    assert match.edges == []
    assert match.no_dataset == ["shop"]
    assert match.unmatched == []


def test_every_source_and_schema_on_one_table_is_linked():
    match = match_ingestion_sources([
        _dlt("orders"), _dlt("orders", schema="shop2"),
        _source("orders"), _source("orders", source="legacy"),
    ])
    assert len(match.edges) == 4


def test_two_databases_are_ambiguous():
    match = match_ingestion_sources([
        _dlt("orders"), _source("orders"), _source("orders", database="prod", source="p"),
    ])
    assert match.edges == []
    assert match.ambiguous == ["table.dlt.shop.orders"]


def test_dbt_models_never_match():
    model = Entity(id="model.shop.orders", name="orders", type=EntityType.MODEL,
                   source_connector="dbt", metadata={"schema": "raw"})
    assert match_ingestion_sources([_dlt("orders"), model]).edges == []


# ── SQL references (`<dataset>.<table>`) ──────────────────────────────────────

def test_reference_goes_through_the_source_even_when_it_is_aliased():
    index = build_reference_index([_dlt("orders"), _source("sales", identifier="orders")])
    assert index["raw.orders"] == "source.shop.raw.sales"


def test_reference_without_one_source_goes_to_the_dlt_table():
    assert build_reference_index([_dlt("orders")]) == {"raw.orders": "table.dlt.shop.orders"}
    both = [_dlt("orders"), _source("a", identifier="orders"), _source("b", identifier="orders")]
    assert build_reference_index(both)["raw.orders"] == "table.dlt.shop.orders"


def test_reference_never_guesses():
    assert build_reference_index([_dlt("orders", dataset="")]) == {}
    assert build_reference_index([_dlt("orders"), _dlt("orders", schema="shop2")]) == {}
    databases = [_dlt("orders"), _source("a", identifier="orders"),
                 _source("b", identifier="orders", database="prod")]
    assert "raw.orders" not in build_reference_index(databases)


def test_dlt_does_not_displace_another_owner():
    model = Entity(id="model.shop.orders", name="orders", type=EntityType.MODEL,
                   source_connector="dbt", metadata={"schema": "raw"})
    assert build_reference_index([_dlt("orders"), model])["raw.orders"] == "model.shop.orders"
