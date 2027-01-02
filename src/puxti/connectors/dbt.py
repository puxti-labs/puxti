import hashlib
import json
import logging
import re
from pathlib import Path

import yaml

from puxti.connectors.base import BaseConnector, fingerprint_files
from puxti.connectors.sql_utils import (
    _match_case,
    first_jinja_span_containing,
    first_qualified_column_ref,
    mentions_in_jinja,
    output_columns,
    parses,
    rename_column_fully,
    rename_column_in_sql,
    sql_dialect,
)
from puxti.models import (
    ChangeType,
    Edge,
    EdgeType,
    Entity,
    EntityType,
    FileDiff,
    SemanticChangeEvent,
    SourceFingerprint,
    UnverifiedEntity,
    UnverifiedReason,
)

_logger = logging.getLogger(__name__)

# Manifest fields dbt rewrites on every parse even when the project is
# unchanged. Left in, every `dbt parse` would look like a change.
_VOLATILE_METADATA_KEYS = (
    "generated_at",
    "invocation_id",
    "invocation_started_at",
    "run_started_at",
    # Per machine, not project content: the anonymous tracking id from
    # ~/.dbt/.user.yml (new on every fresh CI runner), its opt-in flag, the
    # DBT_ENV_CUSTOM_ENV_* variables, and the dbt release. Two checkouts of the
    # same files must hash the same; what a dbt release parses differently
    # still shows in the nodes.
    "user_id",
    "send_anonymous_usage_stats",
    "env",
    "dbt_version",
)

# Resource fields `dbt compile` adds and `dbt parse` does not. They derive from
# raw_code and config, which stay in the hash, and the scanner never reads them.
_COMPILE_ONLY_KEYS = frozenset(
    {
        "created_at",
        "compiled",
        "compiled_code",
        "compiled_path",
        "extra_ctes",
        "extra_ctes_injected",
    }
)

# Where the checkout lives on this machine (a seed's absolute `root_path`), not
# project content: two checkouts of the same files must hash the same, so a
# graph scanned in CI matches a developer's identical checkout.
_LOCATION_KEYS = frozenset({"root_path"})

_UNHASHED_RESOURCE_KEYS = _COMPILE_ONLY_KEYS | _LOCATION_KEYS


def _stable_manifest(manifest: dict) -> dict:
    """The manifest minus per-invocation noise: metadata run fields, and each
    resource's top-level `created_at`, compile output and checkout location. Only resource-level
    keys are dropped; a column or config key of that name is project content
    and stays."""
    stable = dict(manifest)
    stable["metadata"] = {
        k: v for k, v in manifest.get("metadata", {}).items() if k not in _VOLATILE_METADATA_KEYS
    }
    for key, collection in manifest.items():
        if key == "metadata" or not isinstance(collection, dict):
            continue
        cleaned: dict = {}
        for rid, resource in collection.items():
            if isinstance(resource, dict):
                resource = {k: v for k, v in resource.items() if k not in _UNHASHED_RESOURCE_KEYS}
            elif isinstance(resource, list):  # `disabled`: id → list of resources
                resource = [
                    {k: v for k, v in r.items() if k not in _UNHASHED_RESOURCE_KEYS}
                    if isinstance(r, dict)
                    else r
                    for r in resource
                ]
            cleaned[rid] = resource
        stable[key] = cleaned
    return stable


class ColumnRenameCollisionError(Exception):
    """A column rename would give the renamed model two columns with the same name."""

    def __init__(
        self, model_name: str, old_name: str, new_name: str, *, yaml_only: bool = False
    ) -> None:
        self.model_name = model_name
        self.old_name = old_name
        self.new_name = new_name
        self.yaml_only = yaml_only
        found = (
            f"its YAML documents a column named `{new_name}`, although its SQL does "
            f"not output one. Remove that stale `columns:` entry or pick another name."
            if yaml_only
            else f"its SQL already outputs a column named `{new_name}`. Pick another "
            f"name, or rename or drop the existing `{new_name}` first."
        )
        super().__init__(
            f"Refusing to rename `{old_name}` → `{new_name}` on model `{model_name}`: {found}"
        )


class DbtConnector(BaseConnector):
    """Connector for dbt Core and dbt Cloud projects.

    Reads the dbt manifest.json to extract models, columns, sources, MetricFlow
    metrics, and lineage.
    Generates file diffs for structural changes (column renames, model updates).

    Config keys:
        project_dir   - path to the dbt project root (contains dbt_project.yml)
        manifest_path - optional override for manifest.json location
                        defaults to {project_dir}/target/manifest.json
    """

    name = "dbt"

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.project_dir = Path(config["project_dir"])
        self.manifest_path = Path(
            config.get("manifest_path", self.project_dir / "target" / "manifest.json")
        )
        self._manifest: dict | None = None

    # ── Internal ──────────────────────────────────────────────────────────────

    def _load_manifest(self) -> dict:
        if self._manifest is None:
            if not self.manifest_path.exists():
                raise FileNotFoundError(
                    f"dbt manifest not found at {self.manifest_path}. "
                    "Run `dbt compile` or `dbt run` to generate it."
                )
            with open(self.manifest_path) as f:
                self._manifest = json.load(f)
        return self._manifest

    def _model_file_path(self, node: dict) -> Path:
        """Absolute path to a model's SQL file."""
        return self.project_dir / node["original_file_path"]

    def _dialect(self) -> str | None:
        """The sqlglot dialect matching the project's adapter, if sqlglot has one."""
        return sql_dialect(self._load_manifest().get("metadata", {}).get("adapter_type"))

    def _outputs_column(self, sql: str, name: str) -> bool:
        return name.casefold() in (output_columns(sql, self._dialect()) or set())

    @staticmethod
    def _documents_column(node: dict, name: str) -> bool:
        return name.casefold() in {
            col.get("name", key).casefold() for key, col in node.get("columns", {}).items()
        }

    def _collision_error(
        self, node: dict, sql: str, old_name: str, new_name: str
    ) -> ColumnRenameCollisionError | None:
        """The error for a rename whose new name is already on this model, if any.

        A column only the YAML documents counts too: renaming onto it would leave
        two `columns:` entries with one name, and dbt silently keeps the last, so
        the stale entry would replace the renamed column's description and
        contract data_type.
        """
        if self._outputs_column(sql, new_name):
            return ColumnRenameCollisionError(node["name"], old_name, new_name)
        if self._documents_column(node, new_name):
            return ColumnRenameCollisionError(node["name"], old_name, new_name, yaml_only=True)
        return None

    def check_column_rename(self, entity_id: str, old_name: str, new_name: str) -> None:
        """Refuse a rename whose new name already exists on the renamed model.

        Cheap enough to run before capture, so a doomed rename costs no LLM call
        and leaves no enrichment behind. Generation repeats it, and also flags any
        dependent that already has new_name. Without a manifest there is nothing
        to check against.

        Raises ColumnRenameCollisionError.
        """
        try:
            manifest = self._load_manifest()
        except FileNotFoundError:
            return
        # The exact node when the entity ID names one, so a same-named model in
        # another package cannot refuse this rename.
        source_node_id = _source_node_id(manifest, entity_id)
        source_model_name = _source_model_name(entity_id)
        for node_id, node in manifest.get("nodes", {}).items():
            if source_node_id:
                if node_id != source_node_id:
                    continue
            elif node.get("resource_type") != "model" or node.get("name") != source_model_name:
                continue
            model_path = self._model_file_path(node)
            sql = model_path.read_text() if model_path.exists() else ""
            # Refuse only where generation would: a model it skips (Jinja or
            # qualified reference) or leaves unchanged is never refused there.
            # Unchanged covers a model the first hop's PR already renamed, so
            # re-running capture on it still reaches its dependents.
            if mentions_in_jinja(sql, old_name):
                continue
            try:
                renamed = rename_column_fully(sql, old_name, new_name)
            except ValueError:
                continue  # invalid new_name: generation reports it
            if renamed is None or renamed == sql:
                continue
            collision = self._collision_error(node, sql, old_name, new_name)
            if collision:
                raise collision

    # ── BaseConnector ─────────────────────────────────────────────────────────

    async def health_check(self) -> bool:
        try:
            self._load_manifest()
            return True
        except FileNotFoundError:
            return False

    async def extract_entities(self) -> list[Entity]:
        """Extract dbt models, their columns, sources, and metrics as entities."""
        manifest = self._load_manifest()
        project_name = manifest.get("metadata", {}).get("project_name", "")
        entities: list[Entity] = []

        for node_id, node in manifest.get("nodes", {}).items():
            if node.get("resource_type") != "model":
                continue

            # Model entity
            model_entity = Entity(
                id=node_id,
                name=node["name"],
                type=EntityType.MODEL,
                source_connector="dbt",
                project=project_name,
                metadata={
                    "path": node.get("original_file_path", ""),
                    "schema": node.get("schema", ""),
                    "database": node.get("database", ""),
                    "description": node.get("description", ""),
                    "tags": node.get("tags", []),
                },
            )
            entities.append(model_entity)

            # Column entities for this model
            for col_name, col_meta in node.get("columns", {}).items():
                col_entity = Entity(
                    id=f"{node_id}.{col_name}",
                    name=col_name,
                    type=EntityType.COLUMN,
                    source_connector="dbt",
                    project=project_name,
                    metadata={
                        "model_id": node_id,
                        "model_name": node["name"],
                        "description": col_meta.get("description", ""),
                        "data_type": col_meta.get("data_type", ""),
                    },
                )
                entities.append(col_entity)

        # Sources as table entities
        for source_id, source in manifest.get("sources", {}).items():
            source_entity = Entity(
                id=source_id,
                name=source["name"],
                type=EntityType.TABLE,
                source_connector="dbt",
                project=project_name,
                metadata={
                    "source_name": source.get("source_name", ""),
                    "identifier": source.get("identifier") or source["name"],
                    "schema": source.get("schema", ""),
                    "database": source.get("database", ""),
                    "description": source.get("description", ""),
                },
            )
            entities.append(source_entity)

        # MetricFlow metrics. dbt writes them to manifest.json next to
        # semantic_manifest.json, keyed metric.<project>.<name> — the same ID
        # `puxti define` gives a proposed metric, so the two reconcile on upsert.
        for metric_id, metric in manifest.get("metrics", {}).items():
            entities.append(
                Entity(
                    id=metric_id,
                    name=metric["name"],
                    type=EntityType.METRIC,
                    source_connector="dbt",
                    project=project_name,
                    metadata={
                        "description": metric.get("description", ""),
                        "label": metric.get("label") or "",
                        "metric_type": metric.get("type", ""),
                    },
                )
            )

        return entities

    async def extract_lineage(self) -> list[Edge]:
        """Extract model-to-model, model-to-source, and metric dependencies.

        A simple or cumulative metric depends on a semantic model, which is not
        an entity; its edge goes to the model behind that semantic model. Derived
        and ratio metrics depend on their input metrics.
        """
        manifest = self._load_manifest()
        edges: list[Edge] = []

        for node_id, node in manifest.get("nodes", {}).items():
            if node.get("resource_type") != "model":
                continue

            for dep_id in node.get("depends_on", {}).get("nodes", []):
                edges.append(
                    Edge(
                        from_entity_id=node_id,
                        to_entity_id=dep_id,
                        type=EdgeType.DEPENDS_ON,
                        connector="dbt",
                    )
                )

        semantic_models = manifest.get("semantic_models", {})
        for metric_id, metric in manifest.get("metrics", {}).items():
            targets: list[str] = []
            for dep_id in metric.get("depends_on", {}).get("nodes", []):
                if not dep_id.startswith("semantic_model."):
                    targets.append(dep_id)
                    continue
                models = semantic_models.get(dep_id, {}).get("depends_on", {}).get("nodes", [])
                if not models:
                    _logger.warning(
                        "Metric %s depends on %s, which resolves to no model; "
                        "no lineage edge written for it.",
                        metric_id,
                        dep_id,
                    )
                targets.extend(models)
            for target_id in dict.fromkeys(targets):
                edges.append(
                    Edge(
                        from_entity_id=metric_id,
                        to_entity_id=target_id,
                        type=EdgeType.DEPENDS_ON,
                        connector="dbt",
                    )
                )

        return edges

    def get_seed_definitions(self) -> dict[str, str]:
        """Return {metric_id: definition} for every MetricFlow metric, built from
        its YAML description and type params — no LLM, since the metric spec
        already states what it computes."""
        manifest = self._load_manifest()
        measures: dict[str, tuple[str, dict]] = {}
        for semantic_model in manifest.get("semantic_models", {}).values():
            for measure in semantic_model.get("measures", []):
                measures[measure["name"]] = (semantic_model.get("name", ""), measure)
        return {
            metric_id: _metric_definition(metric, measures)
            for metric_id, metric in manifest.get("metrics", {}).items()
        }

    def source_fingerprint(self) -> SourceFingerprint | None:
        """Hash of the manifest (minus per-parse timestamps) plus every model SQL
        file the scanner reads from disk, so a SQL edit not yet re-parsed into
        the manifest still counts as a change."""
        try:
            manifest = self._load_manifest()
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            _logger.warning("Cannot parse %s, will rescan: %s", self.manifest_path, exc)
            return None
        sql_files = [
            self._model_file_path(node)
            for node in manifest.get("nodes", {}).values()
            if node.get("resource_type") == "model"
        ]
        files = fingerprint_files(self.project_dir, [p for p in sql_files if p.exists()])
        if files is None:
            return None
        canonical = json.dumps(_stable_manifest(manifest), sort_keys=True, default=str)
        digest = hashlib.sha256(canonical.encode() + b"\0" + files.digest.encode()).hexdigest()
        return SourceFingerprint(source=str(self.manifest_path.resolve()), digest=digest)

    def get_project_name(self) -> str:
        """Return the dbt project name from the manifest metadata."""
        return self._load_manifest().get("metadata", {}).get("project_name", "")

    def owns_entity(self, entity_id: str) -> bool:
        """True for the project's own nodes (`model.<project>.<name>`). A node of an
        installed package has the same ID in every project that installs it, so its
        absence here does not mean it is gone. Manifests from old dbt versions do
        not name the project; nothing is claimed then."""
        project = self.get_project_name()
        return bool(project) and entity_id.split(".")[1:2] == [project]

    def find_model_path(self, entity_id: str) -> str | None:
        """Repo-relative path of a model's SQL file, or None if unknown."""
        try:
            manifest = self._load_manifest()
        except FileNotFoundError:
            return None
        node = manifest.get("nodes", {}).get(entity_id)
        if not node:
            return None
        model_path = self._model_file_path(node)
        if not model_path.exists():
            return None
        return str(model_path.relative_to(self.project_dir))

    def get_model_sql_map(self) -> dict[str, str]:
        """Return {node_id: sql_content} for all model nodes.

        Used by the scanner and redefiner to give the LLM full SQL context
        when generating definitions and reasoning about semantic changes.
        """
        manifest = self._load_manifest()
        sql_map: dict[str, str] = {}
        for node_id, node in manifest.get("nodes", {}).items():
            if node.get("resource_type") != "model":
                continue
            model_path = self._model_file_path(node)
            if model_path.exists():
                sql_map[node_id] = model_path.read_text()
        return sql_map

    async def generate_changes(
        self, event: SemanticChangeEvent
    ) -> tuple[list[FileDiff], list[UnverifiedEntity]]:
        """Generate file diffs for a semantic change event.

        Returns (diffs, unverified_entities). unverified_entities contains
        entities flagged as potentially affected but skipped because they could
        not be safely propagated (e.g. no direct ref() to the source model).

        Supported change types:
        - STRUCTURAL (column rename): finds all model SQL files referencing
          the old column name and replaces with the new name.
        """
        if event.change_type == ChangeType.STRUCTURAL:
            return await self._generate_column_rename_diffs(event)

        # SEMANTIC and SURFACE changes: no unverified entities.
        diffs = await self._generate_semantic_diffs(event)
        return diffs, []

    # ── Change generators ─────────────────────────────────────────────────────

    async def _generate_column_rename_diffs(
        self, event: SemanticChangeEvent
    ) -> tuple[list[FileDiff], list[UnverifiedEntity]]:
        """Case 1 — column rename.

        Only touches models that DIRECTLY reference the source model via
        ref(). This is the safe single-hop approach: without column-level
        lineage we cannot know whether a transitive dependent's bare
        reference to old_name traces back to the renamed column or to an
        unrelated column with the same name in a different upstream model.

        Returns (diffs, unverified_entities). unverified_entities lists
        entities that were in affected_entity_ids but skipped — these may
        still need manual review, especially in non-standard layered models.

        Deeper hops are handled by re-running capture after the first PR
        is merged, at which point the intermediate model already outputs
        the new column name.

        Each rewritten model's schema.yml follows its SQL (see
        _schema_yml_diffs). A model whose rewrite no longer parses, or a
        dependent that already has new_name, is flagged unverified and not
        written. If the source model already has new_name the rename is refused:
        the method raises ColumnRenameCollisionError and returns no diffs at all.
        """
        old_name: str = event.change.get("before", {}).get("name", "")
        new_name: str = event.change.get("after", {}).get("name", "")

        if not old_name or not new_name:
            return [], []

        source_model_name = _source_model_name(event.entity_id)

        manifest = self._load_manifest()
        source_node_id = _source_node_id(manifest, event.entity_id)
        dialect = self._dialect()
        affected_ids = set(event.affected_entity_ids or [])
        diffs: list[FileDiff] = []
        unverified: list[UnverifiedEntity] = []
        renamed_outputs: dict[str, dict] = {}

        for node_id, node in manifest.get("nodes", {}).items():
            if node.get("resource_type") != "model":
                continue

            # Skip models not in the affected set (when capture identified them).
            if affected_ids and node_id not in affected_ids:
                continue

            model_path = self._model_file_path(node)
            if not model_path.exists():
                continue

            original_sql = model_path.read_text()

            # Only process the source model itself or models that directly
            # reference it via ref(). Track everything else as unverified —
            # the column may come from a different upstream source (e.g. mixed
            # raw/prep layering, shared column names across unrelated models).
            # Match the exact node when the event ID names one, so a model with
            # the same name in another package, or a dependent of that model,
            # is not treated as the source or one of its dependents.
            if source_node_id:
                is_source = node_id == source_node_id
                upstream = node.get("depends_on", {}).get("nodes") or []
                if upstream:
                    is_direct_dependent = source_node_id in upstream
                else:
                    # Use the manifest name: for a versioned model the last
                    # ID segment is the version ("v1"), not the model name.
                    is_direct_dependent = _references_model(
                        original_sql,
                        manifest["nodes"][source_node_id].get("name", source_model_name),
                        package=source_node_id.split(".")[1],
                    )
            else:
                is_source = node["name"] == source_model_name
                is_direct_dependent = _references_model(original_sql, source_model_name)
            if source_model_name and not (is_source or is_direct_dependent):
                unverified.append(
                    UnverifiedEntity(
                        entity_id=node_id,
                        reason=UnverifiedReason.NOT_DIRECT_DEPENDENT,
                        is_source=False,
                    )
                )
                continue

            # A reference inside a Jinja span (macro argument, {% set %}, comment)
            # cannot be renamed at the text level. Renaming only the plain SQL
            # would leave the model half-renamed, so skip it for manual review.
            if mentions_in_jinja(original_sql, old_name):
                _logger.warning(
                    "Skipping rename of `%s` in model `%s`: column is referenced "
                    "inside a Jinja expression; flagged as unverified",
                    old_name,
                    node["name"],
                )
                unverified.append(
                    UnverifiedEntity(
                        entity_id=node_id,
                        reason=UnverifiedReason.JINJA_REFERENCE,
                        detail=first_jinja_span_containing(original_sql, old_name),
                        is_source=is_source,
                    )
                )
                continue

            try:
                updated_sql = rename_column_fully(original_sql, old_name, new_name)
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to apply rename `{old_name}` → `{new_name}` "
                    f"in model `{node['name']}` ({model_path})"
                ) from exc

            # Qualified references (alias.col) are never rewritten, so renaming
            # the bare ones alone would leave broken SQL. Never write a partial
            # rename: flag the whole model for manual review.
            if updated_sql is None:
                _logger.warning(
                    "Skipping rename of `%s` in model `%s`: column has qualified "
                    "references that cannot be renamed safely; flagged as unverified",
                    old_name,
                    node["name"],
                )
                unverified.append(
                    UnverifiedEntity(
                        entity_id=node_id,
                        reason=UnverifiedReason.QUALIFIED_REFERENCE,
                        detail=first_qualified_column_ref(original_sql, old_name),
                        is_source=is_source,
                    )
                )
                continue

            if updated_sql == original_sql:
                # No replacement was made. Flag the source model anyway:
                # its rename did not land anywhere.
                if is_source:
                    unverified.append(
                        UnverifiedEntity(
                            entity_id=node_id,
                            reason=UnverifiedReason.NO_CHANGE,
                            is_source=True,
                        )
                    )
                continue

            collision = self._collision_error(node, original_sql, old_name, new_name)
            if collision:
                if is_source:
                    raise collision
                where = "its YAML documents" if collision.yaml_only else "its SQL already outputs"
                _logger.warning(
                    "Skipping rename of `%s` in model `%s`: %s a column named `%s`; "
                    "flagged as unverified",
                    old_name,
                    node["name"],
                    where,
                    new_name,
                )
                unverified.append(
                    UnverifiedEntity(
                        entity_id=node_id,
                        reason=UnverifiedReason.NEW_NAME_EXISTS,
                        detail=(
                            f"YAML documents `{new_name}`"
                            if collision.yaml_only
                            else f"SQL already outputs `{new_name}`"
                        ),
                        is_source=False,
                    )
                )
                continue

            if parses(original_sql, dialect) and not parses(updated_sql, dialect):
                _logger.warning(
                    "Skipping rename of `%s` → `%s` in model `%s`: the rewritten SQL "
                    "no longer parses; flagged as unverified",
                    old_name,
                    new_name,
                    node["name"],
                )
                unverified.append(
                    UnverifiedEntity(
                        entity_id=node_id,
                        reason=UnverifiedReason.REWRITE_DOES_NOT_PARSE,
                        is_source=is_source,
                    )
                )
                continue

            if self._documents_column(node, old_name) or self._outputs_column(
                original_sql, old_name
            ):
                renamed_outputs[node_id] = node

            diffs.append(
                FileDiff(
                    file_path=str(model_path.relative_to(self.project_dir)),
                    before=original_sql,
                    after=updated_sql,
                    connector="dbt",
                    description=(
                        f"Renamed column `{old_name}` → `{new_name}` in model `{node['name']}`"
                    ),
                )
            )

        diffs.extend(self._schema_yml_diffs(renamed_outputs, old_name, new_name))
        return diffs, unverified

    def _schema_yml_diffs(
        self, models: dict[str, dict], old_name: str, new_name: str
    ) -> list[FileDiff]:
        """Rename old_name in the YAML that documents the rewritten models.

        In the file each model's patch_path names: its `columns:` entry, so the
        column's tests, description, meta and contract data_type move with it,
        and its model-level constraint column lists. In every file the manifest
        defines a relationships test on one of these models (by exact node, from
        the test's depends_on): each test whose `to:` refs one of them and whose
        `field:` is old_name.

        Only the renamed scalars' characters change (located with yaml.compose),
        so comments, ordering and formatting stay exactly as the user wrote them.
        """
        if not models:
            return []

        documented: dict[str, set[str]] = {}  # yaml path → models it documents
        for node in models.values():
            if node.get("patch_path"):
                path = node["patch_path"].split("://", 1)[-1]
                documented.setdefault(path, set()).add(node["name"])

        renamed = {(node_id.split(".")[1], node["name"]) for node_id, node in models.items()}
        test_files = set()
        for test in self._load_manifest().get("nodes", {}).values():
            metadata = test.get("test_metadata") or {}
            field = (metadata.get("kwargs") or {}).get("field")
            if (
                test.get("resource_type") == "test"
                and metadata.get("name") == "relationships"
                and isinstance(field, str)
                and field.casefold() == old_name.casefold()
                and set(test.get("depends_on", {}).get("nodes") or []) & set(models)
                and test.get("original_file_path")
            ):
                test_files.add(test["original_file_path"])

        diffs: list[FileDiff] = []
        for rel_path in sorted(set(documented) | test_files):
            yaml_path = self.project_dir / rel_path
            if not yaml_path.exists():
                _logger.warning("Schema file `%s` not found; not updated", rel_path)
                continue
            original = yaml_path.read_text()
            try:
                documents = list(yaml.compose_all(original))
            except yaml.YAMLError as exc:
                _logger.warning("Schema file `%s` does not parse (%s); not updated", rel_path, exc)
                continue

            scalars: list[yaml.ScalarNode] = []
            for document in documents:
                scalars += _documented_column_scalars(
                    document, documented.get(rel_path, set()), old_name
                )
                scalars += _relationships_field_scalars(document, renamed, old_name)

            updated = _replace_scalars(original, scalars, old_name, new_name)
            if updated != original:
                diffs.append(
                    FileDiff(
                        file_path=rel_path,
                        before=original,
                        after=updated,
                        connector="dbt",
                        description=(f"Renamed column `{old_name}` → `{new_name}` in `{rel_path}`"),
                    )
                )
        return diffs

    async def _generate_semantic_diffs(self, event: SemanticChangeEvent) -> list[FileDiff]:
        """Case 3 — definition redefinition and Case 2 — attribute surfacing.

        For non-deterministic changes, we generate a proposed diff with the
        full reasoning chain embedded as a comment in the PR description.
        The human reviews the reasoning and corrects where the logic broke down.
        """
        # Semantic diffs require LLM reasoning — delegated to the propagation
        # engine which has access to the Anthropic client and the full
        # Knowledge Graph context. Return empty here; the propagation engine
        # calls the LLM and then calls generate_changes again with enriched
        # change data if it needs connector-specific file generation.
        return []


def _source_model_name(entity_id: str) -> str:
    """The renamed model's name, from a column entity id.

    e.g. "model.jaffle_shop.orders.order_date" → "orders"
    e.g. "sports_sims.prep.nba_results_log.type" → "nba_results_log"
    """
    entity_parts = entity_id.rsplit(".", 1)
    model_part = entity_parts[0] if len(entity_parts) == 2 else entity_id
    return model_part.rsplit(".", 1)[-1]


# ── schema.yml utilities ──────────────────────────────────────────────────────

# ref('model'), ref("model"), ref('package', 'model'), ref('model', v=2)
_REF = re.compile(r"""^\s*ref\(\s*['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]+)['"])?""")


def _get(mapping: yaml.Node, key: str) -> yaml.Node | None:
    if not isinstance(mapping, yaml.MappingNode):
        return None
    for key_node, value_node in mapping.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return value_node
    return None


def _items(node: yaml.Node | None) -> list[yaml.Node]:
    return node.value if isinstance(node, yaml.SequenceNode) else []


def _is_name(node: yaml.Node | None, name: str) -> bool:
    return isinstance(node, yaml.ScalarNode) and node.value.casefold() == name.casefold()


def _documented_column_scalars(
    document: yaml.Node, model_names: set[str], old_name: str
) -> list[yaml.ScalarNode]:
    """The old_name scalars of these models' columns: entries and constraint lists."""
    found: list[yaml.ScalarNode] = []
    for model in _items(_get(document, "models")):
        name = _get(model, "name")
        if not isinstance(name, yaml.ScalarNode) or name.value not in model_names:
            continue
        for column in _items(_get(model, "columns")):
            column_name = _get(column, "name")
            if _is_name(column_name, old_name):
                found.append(column_name)
        for constraint in _items(_get(model, "constraints")):
            found += [c for c in _items(_get(constraint, "columns")) if _is_name(c, old_name)]
    return found


def _relationships_field_scalars(
    node: yaml.Node, models: set[tuple[str, str]], old_name: str
) -> list[yaml.ScalarNode]:
    """`field:` scalars of relationships tests that point old_name at these models.

    models holds (package, name) pairs. A package-qualified ref('pkg', 'm')
    must match both; a bare ref('m') matches on the name. Covers both argument
    styles: `relationships: {to:, field:}` and dbt 1.10's
    `relationships: {arguments: {to:, field:}}`.
    """
    found: list[yaml.ScalarNode] = []
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == "relationships":
                args = _get(value_node, "arguments") or value_node
                to, field = _get(args, "to"), _get(args, "field")
                ref = _REF.match(to.value) if isinstance(to, yaml.ScalarNode) else None
                if ref and _refs_one_of(ref, models) and _is_name(field, old_name):
                    found.append(field)
            found += _relationships_field_scalars(value_node, models, old_name)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            found += _relationships_field_scalars(item, models, old_name)
    return found


def _refs_one_of(ref: re.Match, models: set[tuple[str, str]]) -> bool:
    if ref.group(2):  # ref('package', 'model')
        return (ref.group(1), ref.group(2)) in models
    return ref.group(1) in {name for _, name in models}


def _replace_scalars(
    text: str, scalars: list[yaml.ScalarNode], old_name: str, new_name: str
) -> str:
    """Rewrite each scalar's characters in place, keeping its quotes and case style."""
    spans: dict[int, tuple[int, str]] = {}
    for scalar in scalars:
        start, end = scalar.start_mark.index, scalar.end_mark.index
        if scalar.style in ("'", '"'):
            start, end = start + 1, end - 1
        spans[start] = (end, _match_case(scalar.value, old_name, new_name))
    for start in sorted(spans, reverse=True):
        end, replacement = spans[start]
        text = text[:start] + replacement + text[end:]
    return text


# ── SQL utilities ─────────────────────────────────────────────────────────────

# Shared with other SQL-patching connectors; kept under the old private name
# because existing callers and tests import it from here.
_rename_column_in_sql = rename_column_in_sql


def _window_text(window: object) -> str:
    """'7 days' from either a {count, granularity} dict or a plain string."""
    if isinstance(window, dict):
        return f"{window.get('count', '')} {window.get('granularity', '')}".strip()
    return str(window)


def _where_text(filter_: dict | None) -> str:
    """The where clauses of a MetricFlow filter, joined with AND, or ''."""
    clauses = [
        f["where_sql_template"].strip()
        for f in (filter_ or {}).get("where_filters", [])
        if f.get("where_sql_template")
    ]
    return " AND ".join(clauses)


def _measure_text(params: dict, measures: dict[str, tuple[str, dict]]) -> str | None:
    """What a simple or cumulative metric aggregates, or None when the manifest
    does not say. Newer specs put agg/expr on the metric instead of a measure."""
    ref = params.get("measure") or {}
    name = ref.get("name", "")
    if name:
        if name in measures:
            semantic_model, measure = measures[name]
            text = (
                f"{measure.get('agg') or 'aggregate'} of {measure.get('expr') or name} "
                f"(measure {name} in semantic model {semantic_model})"
            )
        else:
            text = f"measure {name}"
        where = _where_text(ref.get("filter"))
        return f"{text}, where {where}" if where else text
    if params.get("agg"):
        expr = params.get("expr")
        return f"{params['agg']} of {expr}" if expr else str(params["agg"])
    return None


def _input_text(ref: dict | None) -> str:
    ref = ref or {}
    text = ref.get("name", "")
    where = _where_text(ref.get("filter"))
    if where:
        text += f" (where {where})"
    if ref.get("offset_window"):
        text += f" offset by {_window_text(ref['offset_window'])}"
    if ref.get("offset_to_grain"):
        text += f" offset to start of {ref['offset_to_grain']}"
    if ref.get("alias"):
        text += f" (as {ref['alias']})"
    return text


def _metric_definition(metric: dict, measures: dict[str, tuple[str, dict]]) -> str:
    """Plain-text definition of a MetricFlow metric: its description, then what
    it computes. The description comes first so it is the definition's first
    line wherever only one line is shown."""
    params = metric.get("type_params") or {}
    metric_type = metric.get("type", "")

    aggregated = _measure_text(params, measures)
    if metric_type == "simple":
        formula = f"Simple metric: {aggregated}" if aggregated else "Simple metric."
    elif metric_type == "cumulative":
        cumulative = params.get("cumulative_type_params") or {}
        window = cumulative.get("window") or params.get("window")
        grain = cumulative.get("grain_to_date") or params.get("grain_to_date")
        if window:
            span = f"over a {_window_text(window)} window"
        elif grain:
            span = f"{grain}-to-date"
        else:
            span = "over all time"
        formula = (
            f"Cumulative metric: {aggregated}, {span}"
            if aggregated
            else f"Cumulative metric, {span}."
        )
    elif metric_type == "ratio":
        formula = (
            f"Ratio metric: {_input_text(params.get('numerator'))} / "
            f"{_input_text(params.get('denominator'))}"
        )
    elif metric_type == "derived":
        formula = f"Derived metric: {params.get('expr') or ''}".rstrip()
        inputs = ", ".join(_input_text(i) for i in params.get("metrics") or [])
        if inputs:
            formula += f"\nInputs: {inputs}"
    else:
        formula = f"{metric_type.capitalize() or 'Unknown'} metric."

    where = _where_text(metric.get("filter"))
    if where:
        formula += f"\nFilter: {where}"

    description = (metric.get("description") or "").strip()
    return f"{description}\n\n{formula}" if description else formula


def _source_node_id(manifest: dict, entity_id: str) -> str | None:
    """Return the manifest model node that entity_id belongs to, if it names one.

    "model.jaffle_shop.orders.order_date" → "model.jaffle_shop.orders". IDs in
    another format (e.g. "db.schema.orders.col") return None, and callers fall
    back to matching on the model name.
    """
    node_id = entity_id.rsplit(".", 1)[0]
    node = manifest.get("nodes", {}).get(node_id)
    return node_id if node and node.get("resource_type") == "model" else None


def _references_model(sql: str, model_name: str, package: str | None = None) -> bool:
    """Return True if sql contains a dbt ref() call for model_name.

    Matches ref('orders') and the package-qualified ref('pkg', 'orders'). When
    package is given, a ref qualified with a different package does not match.
    """
    pattern = re.compile(
        r"""ref\s*\(\s*(?:['"](?P<pkg>[\w-]+)['"]\s*,\s*)?['"]"""
        + re.escape(model_name)
        + r"""['"]""",
        re.IGNORECASE,
    )
    return any(
        package is None or m.group("pkg") is None or m.group("pkg").lower() == package.lower()
        for m in pattern.finditer(sql)
    )
