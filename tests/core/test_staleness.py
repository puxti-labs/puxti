"""check_staleness: the graph against the files it was scanned from, using a
real dbt connector and a real SQLite graph."""

import json
from datetime import UTC, datetime

import pytest

from puxti.connectors.dbt import DbtConnector
from puxti.connectors.sql_views import SqlViewsConnector
from puxti.core.graph import SqliteKnowledgeGraph
from puxti.core.staleness import check_staleness, fingerprint_all
from puxti.models import Entity, EntityType, ScanRun

MANIFEST = {
    "metadata": {"project_name": "shop"},
    "nodes": {
        "model.shop.orders": {
            "resource_type": "model",
            "name": "orders",
            "original_file_path": "models/orders.sql",
            "columns": {},
            "depends_on": {"nodes": []},
        },
    },
    "sources": {},
}


def _dbt_project(tmp_path):
    project = tmp_path / "shop"
    (project / "target").mkdir(parents=True)
    (project / "models").mkdir()
    (project / "target" / "manifest.json").write_text(json.dumps(MANIFEST))
    (project / "models" / "orders.sql").write_text("select 1 as order_id")
    return project


@pytest.fixture
async def graph():
    kg = SqliteKnowledgeGraph(":memory:")
    await kg.connect()
    await kg.upsert_entity(Entity(
        id="model.shop.orders", name="orders", type=EntityType.MODEL,
        source_connector="dbt", project="shop",
    ))
    yield kg
    await kg.close()


async def _record(graph, connectors, at: datetime) -> None:
    for connector, fp in fingerprint_all(connectors):
        await graph.record_scan_run(ScanRun(
            connector=connector.name, source=fp.source, project="shop",
            fingerprint=fp.digest, scanned_at=at,
        ))


async def test_empty_graph_is_stale_even_with_no_connectors():
    kg = SqliteKnowledgeGraph(":memory:")
    await kg.connect()
    try:
        status = await check_staleness(kg, [])
    finally:
        await kg.close()
    assert status.stale is True
    assert status.reasons == ["the Knowledge Graph is empty"]


async def test_no_connectors_means_unknown(graph):
    status = await check_staleness(graph, [])
    assert status.stale is None
    assert status.scanned_at is None


async def test_empty_graph_is_stale(tmp_path):
    kg = SqliteKnowledgeGraph(":memory:")
    await kg.connect()
    try:
        connectors = [DbtConnector({"project_dir": str(_dbt_project(tmp_path))})]
        status = await check_staleness(kg, fingerprint_all(connectors))
    finally:
        await kg.close()
    assert status.stale is True
    assert status.reasons == ["the Knowledge Graph is empty"]


async def test_never_scanned_is_stale_with_no_scan_time(graph, tmp_path):
    connectors = [DbtConnector({"project_dir": str(_dbt_project(tmp_path))})]
    status = await check_staleness(graph, fingerprint_all(connectors))
    assert status.stale is True
    assert status.scanned_at is None
    assert status.reasons[0].startswith("dbt: never scanned from ")


async def test_fresh_then_stale_after_a_manifest_edit(graph, tmp_path):
    project = _dbt_project(tmp_path)
    connectors = [DbtConnector({"project_dir": str(project)})]
    at = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    await _record(graph, connectors, at)

    status = await check_staleness(graph, fingerprint_all(connectors))
    assert (status.stale, status.scanned_at, status.reasons) == (False, at, [])

    edited = json.loads(json.dumps(MANIFEST))
    edited["nodes"]["model.shop.orders"]["columns"] = {"order_id": {"name": "order_id"}}
    (project / "target" / "manifest.json").write_text(json.dumps(edited))

    # A fresh connector, as each MCP call builds: DbtConnector caches the manifest.
    connectors = [DbtConnector({"project_dir": str(project)})]
    status = await check_staleness(graph, fingerprint_all(connectors))
    assert status.stale is True
    # The last scan still happened when it did.
    assert status.scanned_at == at
    assert len(status.reasons) == 1
    assert status.reasons[0].startswith("dbt: changed since the last scan")


async def test_unreadable_manifest_cannot_be_compared(graph, tmp_path):
    project = _dbt_project(tmp_path)
    connectors = [DbtConnector({"project_dir": str(project)})]
    await _record(graph, connectors, datetime(2026, 11, 1, tzinfo=UTC))
    (project / "target" / "manifest.json").write_text("{not json")

    connectors = [DbtConnector({"project_dir": str(project)})]
    status = await check_staleness(graph, fingerprint_all(connectors))
    # Cannot tell is not stale, but scan --if-changed still rescans on the reason.
    assert status.stale is None
    assert status.scanned_at is None
    assert status.reasons == ["dbt: inputs cannot be fingerprinted"]


async def test_scanned_at_is_the_oldest_connector_scan(graph, tmp_path):
    project = _dbt_project(tmp_path)
    (project / "views").mkdir()
    (project / "views" / "v.sql").write_text("create view v as select 1 as x")
    dbt = DbtConnector({"project_dir": str(project)})
    views = SqlViewsConnector({"project_dir": str(project), "views_dir": "views"})
    connectors = [dbt, views]
    old = datetime(2026, 11, 1, tzinfo=UTC)
    new = datetime(2026, 11, 2, tzinfo=UTC)
    fps = dict((c.name, fp) for c, fp in fingerprint_all(connectors))
    # Fingerprints cover the whole connector set, so record with the pair's.
    for name, at in (("dbt", old), ("sql_views", new)):
        await graph.record_scan_run(ScanRun(
            connector=name, source=fps[name].source, project="shop",
            fingerprint=fps[name].digest, scanned_at=at,
        ))

    status = await check_staleness(graph, fingerprint_all(connectors))
    assert status.stale is False
    assert status.scanned_at == old


async def test_a_change_elsewhere_outweighs_an_unreadable_connector(graph, tmp_path):
    project = _dbt_project(tmp_path)
    (project / "views").mkdir()
    (project / "views" / "v.sql").write_text("create view v as select 1 as x")
    connectors = [
        DbtConnector({"project_dir": str(project)}),
        SqlViewsConnector({"project_dir": str(project), "views_dir": "views"}),
    ]
    await _record(graph, connectors, datetime(2026, 11, 1, tzinfo=UTC))
    (project / "target" / "manifest.json").write_text("{not json")
    (project / "views" / "v.sql").write_text("create view v as select 2 as x")

    connectors = [
        DbtConnector({"project_dir": str(project)}),
        SqlViewsConnector({"project_dir": str(project), "views_dir": "views"}),
    ]
    status = await check_staleness(graph, fingerprint_all(connectors))
    assert status.stale is True


def _copy_project(src, dst):
    import shutil

    shutil.copytree(src, dst)
    return dst


async def test_any_source_matches_a_scan_from_another_checkout(graph, tmp_path):
    # A shared graph scanned in CI, or another worktree: same files, other path.
    ci = _dbt_project(tmp_path / "ci")
    at = datetime(2026, 11, 1, tzinfo=UTC)
    await _record(graph, [DbtConnector({"project_dir": str(ci)})], at)
    dev = _copy_project(ci, tmp_path / "dev" / "shop")
    connectors = [DbtConnector({"project_dir": str(dev)})]

    status = await check_staleness(graph, fingerprint_all(connectors), any_source=True)
    assert (status.stale, status.scanned_at) == (False, at)

    # scan --if-changed keeps requiring a scan from this path.
    strict = await check_staleness(graph, fingerprint_all(connectors))
    assert strict.stale is True
    assert strict.reasons[0].startswith("dbt: never scanned from ")


async def test_any_source_still_sees_different_contents(graph, tmp_path):
    ci = _dbt_project(tmp_path / "ci")
    await _record(
        graph, [DbtConnector({"project_dir": str(ci)})], datetime(2026, 11, 1, tzinfo=UTC)
    )
    dev = _copy_project(ci, tmp_path / "dev" / "shop")
    (dev / "models" / "orders.sql").write_text("select 2 as order_id")

    connectors = [DbtConnector({"project_dir": str(dev)})]
    status = await check_staleness(graph, fingerprint_all(connectors), any_source=True)
    assert status.stale is True
    assert len(status.reasons) == 1
    assert status.reasons[0].startswith("dbt: changed since the last scan")


async def test_any_source_with_another_project_scanned_is_stale(graph, tmp_path):
    other = _dbt_project(tmp_path / "other")
    await graph.record_scan_run(ScanRun(
        connector="dbt", source=str(other / "target" / "manifest.json"), project="finance",
        fingerprint="x",
    ))
    connectors = [DbtConnector({"project_dir": str(_dbt_project(tmp_path))})]
    status = await check_staleness(graph, fingerprint_all(connectors), any_source=True)
    assert status.stale is True
    assert status.scanned_at is None
    # Looked up by project, so the reason names the project, not a path.
    assert status.reasons == ["dbt: project shop never scanned"]


def test_absolute_paths_inside_the_checkout_do_not_change_the_fingerprint(tmp_path):
    def views(root):
        root.mkdir(parents=True)
        (root / "views").mkdir()
        (root / "views" / "v.sql").write_text("create view v as select 1 as x")
        return SqlViewsConnector({"project_dir": str(root), "views_dir": str(root / "views")})

    [(_, ci)] = fingerprint_all([views(tmp_path / "ci")])
    [(_, dev)] = fingerprint_all([views(tmp_path / "dev")])
    assert ci.digest == dev.digest

    # A relative path is the same in every checkout, so a change to it counts.
    root = tmp_path / "rel"
    (root / "views").mkdir(parents=True)
    (root / "views" / "v.sql").write_text("create view v as select 1 as x")
    (root / "sql").mkdir()
    (root / "sql" / "v.sql").write_text("create view v as select 1 as x")
    a = SqlViewsConnector({"project_dir": str(root), "views_dir": "views"})
    b = SqlViewsConnector({"project_dir": str(root), "views_dir": "sql"})
    assert fingerprint_all([a])[0][1].digest != fingerprint_all([b])[0][1].digest


def test_equivalent_relative_and_absolute_paths_fingerprint_the_same(tmp_path):
    root = tmp_path / "repo"
    (root / "views").mkdir(parents=True)
    (root / "views" / "v.sql").write_text("create view v as select 1 as x")
    rel = SqlViewsConnector({"project_dir": str(root), "views_dir": "views"})
    absolute = SqlViewsConnector({"project_dir": str(root), "views_dir": str(root / "views")})
    assert fingerprint_all([rel])[0][1].digest == fingerprint_all([absolute])[0][1].digest


def test_absolute_manifest_paths_in_two_checkouts_fingerprint_the_same(tmp_path):
    ci, dev = _dbt_project(tmp_path / "ci"), _dbt_project(tmp_path / "dev")

    def at(project):
        return DbtConnector({
            "project_dir": str(project),
            "manifest_path": str(project / "target" / "manifest.json"),
        })

    assert fingerprint_all([at(ci)])[0][1].digest == fingerprint_all([at(dev)])[0][1].digest
