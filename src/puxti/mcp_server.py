"""MCP server exposing puxti's Knowledge Graph to coding agents.

Exposes six read-only tools, none of which calls an LLM. The first five read the Knowledge
Graph; validate_bi_specs reads the BI spec folder and the dbt project's target/ files:
  search_entities   — find entity IDs by name, so agents don't guess them
  impact_of_change  — what depends on an entity and what breaks
  consumers         — direct structural consumers (1-hop lineage)
  definition_history — full version history of an entity's definition
  describe_entity   — type, connector, definition, and semantic edges
  validate_bi_specs — check BI specs against each other and the dbt project

The five graph tools add `scanned_at`, `stale` and `graph` to every response, comparing
the graph with the workspace's files at call time (see puxti.core.staleness), and the
checkout it was scanned from: `scanned_commit`, `scanned_branch`, and on a shared graph
`base_branch` and `base_moved`.
"""

from __future__ import annotations

import asyncio
import json
import logging

from mcp.server.mcpserver import MCPServer

from puxti.connectors.registry import build_configured_connectors
from puxti.core.graph import GraphStore, KnowledgeGraph
from puxti.core.staleness import (
    Staleness,
    check_staleness,
    compare_base,
    fingerprint_all,
    graph_kind,
    workspace_base_branch,
)
from puxti.models import EntityStatus, EntityType
from puxti.settings import settings
from puxti.workspace import load_workspace

mcp = MCPServer(
    "puxti",
    instructions=(
        "Puxti exposes your dbt project's Knowledge Graph. "
        "The other tools take an exact entity_id: call search_entities first to find it "
        "instead of guessing the ID format. "
        "Use impact_of_change or consumers to understand blast radius before making changes. "
        "Use describe_entity to look up what a model or source means. "
        "After editing BI specs, call validate_bi_specs to check them against dbt. "
        "A local graph is populated by `puxti scan` in the project; a shared one by CI. "
        "Every graph tool response except an argument error carries scanned_at, stale and "
        "graph. stale true means the graph may be out of date for this project (files "
        "changed since the last scan, part of it never scanned, or an empty graph): say the "
        "answer may not reflect the current files. "
        "scanned_commit and scanned_branch name the checkout the graph describes, or are "
        "null. On a shared graph, base_moved true means origin/<base_branch> has moved past "
        "scanned_commit (CI has not rescanned); false means it has not, so a difference is "
        "in the user's checkout; null means it cannot be told. "
        'Suggest `puxti scan` only when graph is "local". '
        'A "shared" graph is the team\'s reference, refreshed by CI, '
        "and may not include the user's branch."
    ),
)

SEARCH_MAX_LIMIT = 100

logger = logging.getLogger(__name__)

_graph: GraphStore | None = None
_graph_lock: asyncio.Lock | None = None


async def _get_lock() -> asyncio.Lock:
    global _graph_lock
    if _graph_lock is None:
        _graph_lock = asyncio.Lock()
    return _graph_lock


async def _graph_connect() -> GraphStore:
    global _graph
    lock = await _get_lock()
    async with lock:
        if _graph is None:
            _graph = KnowledgeGraph()
            await _graph.connect()
    return _graph


async def _staleness(graph: GraphStore) -> Staleness:
    """Compare the graph's contents with the workspace's files now, whichever
    checkout scanned it. Advisory: any failure (a broken or unreadable
    .puxti.yml, a bad scan row) means "cannot tell" (stale None) and never
    fails the tool call."""
    try:
        ws = load_workspace()
        dbt_dir = (ws.dbt.project_dir if ws.dbt else None) or settings.dbt_project_dir
        connectors = build_configured_connectors(ws, dbt_project_dir=dbt_dir)
        # Hashing reads every input file (the whole dbt manifest), so it runs
        # off the event loop.
        fingerprints = await asyncio.to_thread(fingerprint_all, connectors)
        shared = graph_kind(graph) == "shared"
        status = await check_staleness(graph, fingerprints, any_source=True, shared=shared)
        if shared:
            # git runs off the event loop too.
            await asyncio.to_thread(compare_base, status, fingerprints, workspace_base_branch(ws))
        return status
    except Exception as exc:
        logger.warning("Cannot check Knowledge Graph staleness: %s", exc)
        return Staleness(stale=None, scanned_at=None)


async def _respond(graph: GraphStore, payload: dict) -> str:
    """Every graph tool's response carries `scanned_at` (oldest last completed
    scan across connectors, ISO 8601, or null), `stale` (true when the files
    differ from that scan, null when they cannot be compared), `graph`
    ("local" or "shared"), `scanned_commit` and `scanned_branch` (the checkout
    the graph was scanned from, or null), and, on a shared graph, `base_branch`
    and `base_moved` (whether origin/<base_branch> has moved past
    scanned_commit; null when that cannot be told, and always null locally)."""
    status = await _staleness(graph)
    payload["scanned_at"] = status.scanned_at.isoformat() if status.scanned_at else None
    payload["stale"] = status.stale
    payload["graph"] = graph_kind(graph)
    payload["scanned_commit"] = status.commit
    payload["scanned_branch"] = status.branch
    payload["base_branch"] = status.base_branch
    payload["base_moved"] = status.base_moved
    return json.dumps(payload)


async def _not_found(graph: GraphStore, entity_id: str) -> str:
    """Error for an unknown entity_id. Only an empty graph means a scan is
    missing; otherwise the ID is wrong, and search_entities finds the right one."""
    if not await graph.has_entities():
        # A scan from a branch would write the branch into a shared graph.
        fix = (
            "Populate it from the base branch, for example in CI."
            if graph_kind(graph) == "shared"
            else "Run `puxti scan` first."
        )
        message = f"Entity '{entity_id}' not found: the Knowledge Graph is empty. {fix}"
    else:
        message = (
            f"Entity '{entity_id}' not found. Call search_entities with its name to find "
            "the exact entity_id instead of guessing the ID format."
        )
    return await _respond(graph, {"error": message})


@mcp.tool()
async def search_entities(query: str, type: str | None = None, limit: int = 20) -> str:
    """Find entities by name or ID. Call this first when you don't have an exact entity_id.

    Matches every word of the query case-insensitively against entity names and
    IDs ("average order" finds average_order_value). Exact name matches rank
    first. Optionally filter by type: table, column, model, view, dag, task,
    dashboard, metric. limit is capped at 100.

    Returns JSON: {query, type,
    results: [{entity_id, name, type, project, status, definition}], total_count,
    truncated, scanned_at, stale, graph, scanned_commit, scanned_branch, base_branch,
    base_moved} where definition is the first line of the
    current definition, or null, and truncated is true when more entities matched than
    limit allowed: narrow the query, pass a type, or raise limit.
    """
    entity_type = None
    if type is not None:
        try:
            entity_type = EntityType(type.lower())
        except ValueError:
            # An argument error, answered without touching the graph.
            valid = ", ".join(t.value for t in EntityType)
            return json.dumps({"error": f"Unknown type '{type}'. Valid types: {valid}."})

    limit = max(1, min(limit, SEARCH_MAX_LIMIT))
    graph = await _graph_connect()
    # One extra row tells a full page apart from a cut-off one.
    hits = await graph.search_entities(query, entity_type=entity_type, limit=limit + 1)
    truncated = len(hits) > limit
    hits = hits[:limit]
    return await _respond(
        graph,
        {
            "query": query,
            "type": entity_type.value if entity_type else None,
            "results": [
                {
                    "entity_id": entity.id,
                    "name": entity.name,
                    "type": entity.type.value,
                    "project": entity.project,
                    "status": entity.status.value,
                    "definition": (
                        definition.description.strip().splitlines()[0]
                        if definition and definition.description.strip()
                        else None
                    ),
                }
                for entity, definition in hits
            ],
            "total_count": len(hits),
            "truncated": truncated,
        },
    )


@mcp.tool()
async def impact_of_change(entity_id: str, change_type: str | None = None) -> str:
    """Show which entities depend on a given entity and would be affected by a change.

    Returns semantic dependents (concept-level) and every structural dependent
    downstream through lineage (models, views, BI datasets, charts and
    dashboards), each with its shortest hop depth. Optionally scope risk annotation with
    change_type: rename (structural risk), redefine (semantic risk),
    drop or type_change (both).

    Returns JSON: {entity_id, change_type,
    dependents: [{entity_id, name, type, hop, relationship}], total_count, scanned_at, stale,
    graph, scanned_commit, scanned_branch, base_branch, base_moved}
    """
    graph = await _graph_connect()
    entity = await graph.get_entity_by_id(entity_id)
    if not entity:
        return await _not_found(graph, entity_id)

    if entity.status == EntityStatus.PROPOSED:
        return await _respond(
            graph,
            {
                "entity_id": entity_id,
                "change_type": change_type,
                "proposed": True,
                "note": "This metric is proposed (defined but not yet implemented by a model). "
                "It has no structural dependents until it is bound to a real entity.",
                "dependents": [],
                "total_count": 0,
            },
        )

    semantic_deps = await graph.get_semantic_dependents_with_depth(entity_id)
    structural_deps = await graph.get_structural_dependents_with_depth(entity_id)

    dep_map: dict[str, dict] = {}
    for dep, hop in semantic_deps:
        entry = dep_map.setdefault(dep.id, {"entity": dep, "hop": hop, "rels": set()})
        entry["rels"].add("semantic")
        entry["hop"] = min(entry["hop"], hop)
    for dep, hop in structural_deps:
        entry = dep_map.setdefault(dep.id, {"entity": dep, "hop": hop, "rels": set()})
        entry["rels"].add("structural")
        entry["hop"] = min(entry["hop"], hop)

    rows = sorted(dep_map.values(), key=lambda r: (r["hop"], r["entity"].name))
    return await _respond(
        graph,
        {
            "entity_id": entity_id,
            "change_type": change_type,
            "dependents": [
                {
                    "entity_id": r["entity"].id,
                    "name": r["entity"].name,
                    "type": r["entity"].type.value,
                    "hop": r["hop"],
                    "relationship": "+".join(sorted(r["rels"])),
                }
                for r in rows
            ],
            "total_count": len(rows),
        },
    )


@mcp.tool()
async def consumers(entity_id: str) -> str:
    """Return the direct structural consumers of an entity.

    These are models that directly reference this source or model in SQL
    lineage (1-hop structural dependents). Use this to know who reads from
    an entity before you change it.

    Returns JSON: {entity_id, consumers: [{entity_id, name, type, project}], total_count,
    scanned_at, stale, graph, scanned_commit, scanned_branch, base_branch, base_moved}
    """
    graph = await _graph_connect()
    entity = await graph.get_entity_by_id(entity_id)
    if not entity:
        return await _not_found(graph, entity_id)

    if entity.status == EntityStatus.PROPOSED:
        return await _respond(
            graph,
            {
                "entity_id": entity_id,
                "proposed": True,
                "note": (
                    "This metric is proposed (not yet implemented). No entity reads from it yet."
                ),
                "consumers": [],
                "total_count": 0,
            },
        )

    deps = await graph.get_structural_dependents(entity_id)
    return await _respond(
        graph,
        {
            "entity_id": entity_id,
            "consumers": [
                {"entity_id": d.id, "name": d.name, "type": d.type.value, "project": d.project}
                for d in deps
            ],
            "total_count": len(deps),
        },
    )


@mcp.tool()
async def definition_history(entity_id: str) -> str:
    """Return the full version history of semantic definitions for an entity.

    Shows how the meaning of an entity has evolved over time — each version
    records the definition text, who wrote it (user or llm), and when.

    Returns JSON: {entity_id,
    history: [{version, description, created_by, created_at}], total_versions,
    scanned_at, stale, graph, scanned_commit, scanned_branch, base_branch, base_moved}
    """
    graph = await _graph_connect()
    entity = await graph.get_entity_by_id(entity_id)
    if not entity:
        return await _not_found(graph, entity_id)

    history = await graph.get_definition_history(entity_id)
    return await _respond(
        graph,
        {
            "entity_id": entity_id,
            "history": [
                {
                    "version": d.version,
                    "description": d.description,
                    "created_by": d.created_by,
                    "created_at": d.created_at.isoformat(),
                }
                for d in history
            ],
            "total_versions": len(history),
        },
    )


@mcp.tool()
async def describe_entity(entity_id: str) -> str:
    """Return full details for a single entity.

    Shows the entity type, source connector, project, current semantic
    definition, and all incoming/outgoing semantic edges. Use this to
    understand what an entity means and how it relates to others.

    Returns JSON: {entity_id, name, type, connector, project, definition, semantic_edges,
    scanned_at, stale, graph, scanned_commit, scanned_branch, base_branch, base_moved}
    """
    graph = await _graph_connect()
    entity = await graph.get_entity_by_id(entity_id)
    if not entity:
        return await _not_found(graph, entity_id)

    definition = await graph.get_latest_definition(entity_id)
    edges = await graph.get_entity_semantic_edges(entity_id)

    is_bound = entity.status == EntityStatus.BOUND
    return await _respond(
        graph,
        {
            "entity_id": entity_id,
            "name": entity.name,
            "type": entity.type.value,
            "connector": entity.source_connector,
            "project": entity.project,
            "status": entity.status.value,
            "bound": is_bound,
            "note": None
            if is_bound
            else (
                "PROPOSED: this metric is defined as intent but not yet implemented by any "
                "model. The definition describes what it should mean. Do NOT report a value "
                "for it as fact. Cite it as a proposed definition only."
            ),
            "definition": {
                "description": definition.description,
                "version": definition.version,
                "created_by": definition.created_by,
                "created_at": definition.created_at.isoformat(),
            }
            if definition
            else None,
            "semantic_edges": [
                {
                    "from_entity_id": e.from_entity_id,
                    "to_entity_id": e.to_entity_id,
                    "type": e.type.value,
                    "description": e.description,
                    "direction": "outgoing" if e.from_entity_id == entity_id else "incoming",
                }
                for e in edges
            ],
        },
    )


@mcp.tool()
async def validate_bi_specs() -> str:
    """Check the workspace's BI specs (datasets, charts, dashboards) against each other
    and the dbt project, offline: schema, references between specs, dbt models, columns,
    column types and dbt metrics. Call it after editing a spec.

    Takes no arguments: the spec folder and dbt project come from .puxti.yml and
    DBT_PROJECT_DIR, as for `puxti validate`. Reads target/manifest.json and, when
    present, target/catalog.json; does not need the Knowledge Graph.

    Returns JSON: {ok, specs_dir, errors, warnings,
    findings: [{path, line, severity, message}]}. ok is false when any error was found;
    warnings mark what could not be checked (for example a column type with no catalog).
    """
    from puxti.core.bi_validate import config_error_report, resolve_dirs, validate
    from puxti.workspace import load_workspace

    try:
        ws = load_workspace()
    except ValueError as exc:  # same shape as a run: the broken config is the one error
        return json.dumps(config_error_report(exc).to_dict())
    specs_dir, dbt_dir = resolve_dirs(ws)
    return json.dumps(validate(specs_dir, dbt_dir).to_dict())
