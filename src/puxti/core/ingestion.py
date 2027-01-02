"""The ingestion layer: tables dlt loads, upstream of the dbt sources that read them.

Connectors are isolated, so the dlt connector cannot know which dbt source reads
a table it describes. This module matches the two on the physical table (dataset
and table name) and finds what reads an ingestion table.

Matching is exact apart from case, which warehouses fold differently. Names in a
dlt schema file are already normalized by the pipeline's naming convention, so no
convention is applied here. No match means no edge.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from puxti.models import (
    Edge,
    EdgeType,
    Entity,
    EntityType,
    UnverifiedEntity,
    UnverifiedReason,
)

if TYPE_CHECKING:
    from puxti.core.graph import GraphStore

CONNECTOR = "dlt"
INGESTION_ID_PREFIX = f"table.{CONNECTOR}."
_SOURCE_ID_PREFIX = "source."  # dbt sources


def is_ingestion_id(entity_id: str) -> bool:
    return entity_id.startswith(INGESTION_ID_PREFIX)


def ingestion_table_id(entity_id: str) -> str:
    """The table a dlt entity ID names: itself, or its parent for a column.
    `table.dlt.<schema>.<table>[.<column>]`; the connector escapes dots in names."""
    return ".".join(entity_id.split(".")[:4])


@dataclass
class IngestionMatch:
    edges: list[Edge] = field(default_factory=list)
    #: IDs of dlt tables in a known dataset that no dbt source reads.
    unmatched: list[str] = field(default_factory=list)
    #: IDs of dlt tables whose dataset and name match sources in several databases.
    ambiguous: list[str] = field(default_factory=list)
    #: dlt schemas with no dataset configured, whose tables cannot be matched.
    no_dataset: list[str] = field(default_factory=list)


def match_ingestion_sources(entities: list[Entity]) -> IngestionMatch:
    """Edges from each dbt source to the dlt table it reads.

    Two sources on one table both get an edge, and so do two dlt schemas loading
    the same table of a shared dataset: dlt merges them into one physical table.
    Sources that agree on schema and table but sit in different databases are
    ambiguous, since a dlt schema does not say which database it loads.
    """
    sources: dict[tuple[str, str], list[Entity]] = {}
    tables: list[Entity] = []
    for entity in entities:
        if entity.type != EntityType.TABLE:
            continue
        if entity.source_connector == CONNECTOR:
            tables.append(entity)
        elif entity.source_connector == "dbt":
            schema = entity.metadata.get("schema")
            identifier = entity.metadata.get("identifier") or entity.name
            if schema:
                sources.setdefault((schema.lower(), identifier.lower()), []).append(entity)

    match = IngestionMatch()
    for table in tables:
        dataset = table.metadata.get("dataset_name")
        if not dataset:
            schema = table.metadata.get("schema_name") or ""
            if schema not in match.no_dataset:
                match.no_dataset.append(schema)
            continue
        readers = sources.get((dataset.lower(), table.name.lower()), [])
        if not readers:
            match.unmatched.append(table.id)
            continue
        if len({(s.metadata.get("database") or "").lower() for s in readers}) > 1:
            match.ambiguous.append(table.id)
            continue
        match.edges.extend(
            Edge(
                from_entity_id=source.id,
                to_entity_id=table.id,
                type=EdgeType.DEPENDS_ON,
                connector=CONNECTOR,
            )
            for source in readers
        )
    return match


async def ingestion_readers(graph: GraphStore, entity_id: str) -> list[UnverifiedEntity]:
    """What reads the changed dlt table, directly (a SQL view) or through a dbt
    source, for manual review.

    A change to a table also reaches its nested tables, which dlt names after it
    and loads with it. A change to a column does not.

    Follows stored edges only. Connectors find dependents by table name, which for
    a dlt table would pick up an unrelated dbt model of the same name.
    """
    table_id = ingestion_table_id(entity_id)
    edges = await graph.get_all_lineage_edges()
    dependents: dict[str, set[str]] = {}
    for edge in edges:
        dependents.setdefault(edge.to_entity_id, set()).add(edge.from_entity_id)

    tables = [table_id]
    if entity_id == table_id:
        for table in tables:  # grows while nested tables are found
            tables += [
                d
                for d in sorted(dependents.get(table, ()))
                if is_ingestion_id(d) and d not in tables
            ]

    via: dict[str, set[str]] = {}
    for table in tables:
        for dependent in dependents.get(table, ()):
            if is_ingestion_id(dependent):
                continue
            if not dependent.startswith(_SOURCE_ID_PREFIX):
                via.setdefault(dependent, set()).add(table)
                continue
            for reader in dependents.get(dependent, ()):
                via.setdefault(reader, set()).add(dependent)
    return [
        UnverifiedEntity(
            entity_id=reader,
            reason=UnverifiedReason.INGESTION_CHANGE,
            detail=f"reads {', '.join(sorted(via[reader]))}",
            is_source=False,
        )
        for reader in sorted(via)
    ]
