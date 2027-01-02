"""Connector for dlt pipelines: the schemas they export, as the ingestion layer.

Reads the schema files a pipeline writes with `export_schema_path`
(`<name>.schema.yaml` or `.json`). Tables become TABLE entities and columns
COLUMN entities; a nested table depends on its parent. dlt itself is not
needed, no pipeline runs, and nothing else in the project is opened: not
`.dlt/secrets.toml`, `config.toml`, or pipeline state.

dlt generates these files, so puxti never patches them. Which dbt source reads a
table is matched in puxti.core.ingestion, since connectors do not see each other.
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from puxti.connectors.base import BaseConnector, fingerprint_files
from puxti.core.ingestion import INGESTION_ID_PREFIX, ingestion_table_id
from puxti.models import (
    Edge,
    EdgeType,
    Entity,
    EntityType,
    FileDiff,
    SemanticChangeEvent,
    SourceFingerprint,
    UnverifiedEntity,
)

logger = logging.getLogger(__name__)

NAMESPACE = "dlt"
SCHEMA_SUFFIXES = (".schema.yaml", ".schema.yml", ".schema.json")
# Prefix dlt reserves for its own tables (_dlt_loads) and columns (_dlt_id).
_SYSTEM_PREFIX = "_dlt_"


@dataclass
class _DltSchema:
    name: str
    path: Path
    tables: dict[str, dict[str, Any]]


def _segment(name: str) -> str:
    """A name as one segment of an entity ID. dlt's `direct` naming convention
    allows dots, which would otherwise shift the ID's parts."""
    return name.replace("%", "%25").replace(".", "%2E")


def dlt_entity_id(schema: str, table: str, column: str | None = None) -> str:
    parts = [schema, table] + ([column] if column is not None else [])
    return INGESTION_ID_PREFIX + ".".join(_segment(p) for p in parts)


class DltConnector(BaseConnector):
    """Connector for a folder of exported dlt schemas.

    Config keys:
        project_dir           - repo root; paths are relative to it
        schemas_dir           - folder holding the exported schemas, relative to
                                project_dir (default: "schemas"). Subfolders are
                                not read: dlt keeps partial import schemas in one.
        dataset_name          - dataset the pipeline loads into, or a mapping of
                                schema name to dataset when they differ. Schema
                                files do not record it; a schema without one
                                matches no dbt source.
        include_system_tables - also read dlt's own tables and columns
                                (default: False)
    """

    name = "dlt"

    def __init__(self, config: dict) -> None:
        # Normalized before it is stored: the config is part of the fingerprint.
        datasets = _dataset_config(config.get("dataset_name"))
        super().__init__({**config, "dataset_name": datasets})
        self.project_dir = Path(config["project_dir"])
        self.schemas_dir = self.project_dir / config.get("schemas_dir", "schemas")
        self._datasets = datasets
        self.include_system = bool(config.get("include_system_tables", False))
        self._schemas: list[_DltSchema] | None = None

    # ── Internal ──────────────────────────────────────────────────────────────

    def _schema_files(self) -> list[Path]:
        if not self.schemas_dir.is_dir():
            return []
        return sorted(
            p
            for p in self.schemas_dir.iterdir()
            if p.name.lower().endswith(SCHEMA_SUFFIXES) and p.is_file()
        )

    def _load(self) -> list[_DltSchema]:
        if self._schemas is not None:
            return self._schemas
        by_name: dict[str, _DltSchema] = {}
        for path in self._schema_files():
            try:
                schema = _parse_schema_file(path)
            except (OSError, ValueError, yaml.YAMLError) as exc:
                logger.warning("Skipping dlt schema %s: %s", path, exc)
                continue
            if schema.name in by_name:
                logger.warning(
                    "Skipping dlt schema %s: schema '%s' was already read from %s",
                    path,
                    schema.name,
                    by_name[schema.name].path,
                )
                continue
            by_name[schema.name] = schema
        if not by_name:
            raise FileNotFoundError(
                f"No readable dlt schema (*.schema.yaml or *.schema.json) in {self.schemas_dir}. "
                "Set export_schema_path on the pipeline and run it, and point "
                "connectors.dlt.schemas_dir in .puxti.yml at that folder "
                "(often schemas/export)."
            )
        if isinstance(self._datasets, dict):
            for name in sorted(set(self._datasets) - set(by_name)):
                logger.warning(
                    "connectors.dlt.dataset_name names a schema that is not in %s: %s",
                    self.schemas_dir,
                    name,
                )
        self._schemas = list(by_name.values())
        return self._schemas

    def _dataset(self, schema_name: str) -> str:
        if isinstance(self._datasets, dict):
            return self._datasets.get(schema_name, "")
        return self._datasets

    def _rel_path(self, file: Path) -> str:
        try:
            return str(file.relative_to(self.project_dir))
        except ValueError:
            return str(file)

    def _keep(self, name: str) -> bool:
        # A naming convention may upper-case the prefix.
        return self.include_system or not name.lower().startswith(_SYSTEM_PREFIX)

    def _tables(self, schema: _DltSchema) -> dict[str, dict[str, Any]]:
        return {name: table for name, table in schema.tables.items() if self._keep(name)}

    # ── BaseConnector ─────────────────────────────────────────────────────────

    async def health_check(self) -> bool:
        try:
            return bool(self._load())
        except FileNotFoundError:
            return False

    def get_project_name(self) -> str:
        return NAMESPACE

    def source_fingerprint(self) -> SourceFingerprint | None:
        """Hash of every schema file in schemas_dir, unreadable ones included, so
        fixing one counts as a change."""
        if not self.schemas_dir.is_dir():
            return None
        return fingerprint_files(self.schemas_dir, self._schema_files())

    async def extract_entities(self) -> list[Entity]:
        entities: list[Entity] = []
        for schema in self._load():
            for table_name, table in self._tables(schema).items():
                table_id = dlt_entity_id(schema.name, table_name)
                columns: dict[str, dict[str, Any]] = table["columns"]
                root = _root_table(schema.tables, table_name)
                entities.append(
                    Entity(
                        id=table_id,
                        name=table_name,
                        type=EntityType.TABLE,
                        source_connector=self.name,
                        project=NAMESPACE,
                        metadata={
                            "path": self._rel_path(schema.path),
                            "schema_name": schema.name,
                            "dataset_name": self._dataset(schema.name),
                            "description": table.get("description") or "",
                            # dlt records these on the root table only.
                            "write_disposition": root.get("write_disposition") or "",
                            "resource": root.get("resource") or "",
                            "primary_key": _hinted(columns, "primary_key"),
                            "merge_key": _hinted(columns, "merge_key"),
                            "parent": table.get("parent") or "",
                        },
                    )
                )
                for column_name, column in columns.items():
                    if not self._keep(column_name):
                        continue
                    entities.append(
                        Entity(
                            id=dlt_entity_id(schema.name, table_name, column_name),
                            name=column_name,
                            type=EntityType.COLUMN,
                            source_connector=self.name,
                            project=NAMESPACE,
                            metadata={
                                "model_id": table_id,
                                "model_name": table_name,
                                "description": column.get("description") or "",
                                "data_type": column.get("data_type") or "",
                                "nullable": column.get("nullable", True),
                                "variant": bool(column.get("variant", False)),
                            },
                        )
                    )
        return entities

    async def extract_lineage(self) -> list[Edge]:
        """An edge from each nested table to its parent."""
        edges: list[Edge] = []
        for schema in self._load():
            tables = self._tables(schema)
            for table_name, table in tables.items():
                parent = table.get("parent")
                if not parent:
                    continue
                if parent not in tables:
                    logger.warning(
                        "dlt table %s.%s names a parent that is not in the schema: %s",
                        schema.name,
                        table_name,
                        parent,
                    )
                    continue
                edges.append(
                    Edge(
                        from_entity_id=dlt_entity_id(schema.name, table_name),
                        to_entity_id=dlt_entity_id(schema.name, parent),
                        type=EdgeType.DEPENDS_ON,
                        connector=self.name,
                    )
                )
        return edges

    def find_model_path(self, entity_id: str) -> str | None:
        """The schema file describing a table, or a column's table."""
        try:
            schemas = self._load()
        except FileNotFoundError:
            return None
        table_id = ingestion_table_id(entity_id)
        for schema in schemas:
            if any(dlt_entity_id(schema.name, name) == table_id for name in self._tables(schema)):
                return self._rel_path(schema.path)
        return None

    async def generate_changes(
        self, event: SemanticChangeEvent
    ) -> tuple[list[FileDiff], list[UnverifiedEntity]]:
        """Nothing: dlt generates these schemas from the data it loads."""
        return [], []


def _dataset_config(value: Any) -> str | dict[str, str]:
    """dataset_name from .puxti.yml: one dataset for every schema, or one each."""
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items() if v}
    if isinstance(value, list):
        raise ValueError(
            "connectors.dlt.dataset_name must be a dataset name, or a mapping of "
            "dlt schema name to dataset name."
        )
    return str(value or "")


def _parse_schema_file(path: Path) -> _DltSchema:
    """Parse one exported schema. Raises ValueError when it is not one."""
    text = path.read_text(encoding="utf-8")
    data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
        raise ValueError("not a dlt schema (no `tables` mapping)")
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("not a dlt schema (no `name`)")
    tables: dict[str, dict[str, Any]] = {}
    for table_name, table in data["tables"].items():
        if not isinstance(table, dict):
            raise ValueError(f"table {table_name!r} is not a mapping")
        columns = table.get("columns") or {}
        if not isinstance(columns, dict) or not all(
            column is None or isinstance(column, dict) for column in columns.values()
        ):
            raise ValueError(f"columns of table {table_name!r} are not mappings")
        if not isinstance(table.get("parent"), str | None):
            raise ValueError(f"parent of table {table_name!r} is not a table name")
        tables[str(table_name)] = {
            **table,
            "columns": {str(c): column or {} for c, column in columns.items()},
        }
    return _DltSchema(name=name, path=path, tables=tables)


def _root_table(tables: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    """The top-level table a nested table descends from; itself when it has no parent."""
    seen = {name}
    while (parent := tables[name].get("parent")) in tables and parent not in seen:
        seen.add(parent)
        name = parent
    return tables[name]


def _hinted(columns: dict[str, dict[str, Any]], hint: str) -> list[str]:
    return [name for name, column in columns.items() if column.get(hint)]
