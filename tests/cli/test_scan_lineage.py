"""A rescan leaves the same lineage as a fresh scan of the same files (#131).

Real connectors and real graphs; only the LLM is mocked."""

import json
import sqlite3

import pytest

from tests.cli.test_dlt import shop  # noqa: F401  (fixture)

DAG = """from airflow.decorators import dag, task

@dag(dag_id="etl")
def etl():
    @task
    def extract(): ...

    @task
    def load(): ...

    {order}
"""


@pytest.fixture
def stack(shop):  # noqa: F811
    """Several connectors at once, referring to each other."""
    root = shop.root
    (root / "views").mkdir()
    (root / "views" / "v.sql").write_text(
        "create view public.v as select id from analytics.stg_orders;"
    )
    (root / "views" / "w.sql").write_text("create view public.w as select id from public.v;")
    (root / "views" / "on_source.sql").write_text(
        "create view public.on_source as select id from raw_shop.orders;"
    )
    (root / "prisma").mkdir()
    (root / "prisma" / "schema.prisma").write_text(
        "model User {\n  id Int @id\n}\n"
        "model Post {\n  id Int @id\n  userId Int\n"
        "  user User @relation(fields: [userId], references: [id])\n}\n"
    )
    (root / "dags").mkdir()
    (root / "dags" / "etl.py").write_text(DAG.format(order="extract >> load"))
    (root / "bi").mkdir()
    (root / "bi" / "dataset.yml").write_text(
        "apiVersion: puxti/v1alpha1\nkind: dataset\nname: orders\nmodel: orders\n"
        "columns: [amount]\nmetrics:\n  - {name: revenue, agg: sum, column: amount}\n"
    )
    (root / "bi" / "chart.yml").write_text(
        "apiVersion: puxti/v1alpha1\nkind: chart\nname: revenue\ndataset: orders\n"
        "type: line\nx: {column: amount}\nmetrics: [revenue]\n"
    )
    with (root / ".puxti.yml").open("a") as f:
        f.write(
            f"  sql_views:\n    project_dir: {root}\n    views_dir: views\n"
            f"  prisma:\n    project_dir: {root}\n"
            f"  airflow:\n    project_dir: {root}\n"
            f"  bi:\n    project_dir: {root}\n"
        )
    return shop


def _edges(s):
    return set(s.rows("SELECT from_id, to_id, connector, type FROM lineage_edges"))


def _manifest(s, change):
    path = s.root / "dbt" / "target" / "manifest.json"
    manifest = json.loads(path.read_text())
    change(manifest)
    path.write_text(json.dumps(manifest))


def _scan(s):
    result, out = s.run("scan")
    assert result.exit_code == 0, result.output
    return out


def _repoint_model(s):
    _manifest(s, lambda m: m["nodes"]["model.shop.order_report"]["depends_on"].update(
        nodes=["model.shop.stg_orders"]))


def _delete_model(s):
    _manifest(s, lambda m: m["nodes"].pop("model.shop.order_report"))


def _delete_source(s):
    def change(m):
        m["sources"].clear()
        m["nodes"]["model.shop.stg_orders"]["depends_on"]["nodes"] = []
    _manifest(s, change)


def _change_identifier(s):
    _manifest(s, lambda m: m["sources"]["source.shop.raw.shop_orders"].update(
        identifier="orders__items"))


def _edit_view(s):
    (s.root / "views" / "v.sql").write_text(
        "create view public.v as select amount from analytics.order_report;"
    )


def _delete_view(s):
    (s.root / "views" / "w.sql").unlink()


def _drop_prisma_relation(s):
    (s.root / "prisma" / "schema.prisma").write_text(
        "model User {\n  id Int @id\n}\nmodel Post {\n  id Int @id\n}\n"
    )


def _delete_prisma_model(s):
    (s.root / "prisma" / "schema.prisma").write_text("model User {\n  id Int @id\n}\n")


def _reverse_dag(s):
    (s.root / "dags" / "etl.py").write_text(DAG.format(order="load >> extract"))


def _rename_dag(s):
    path = s.root / "dags" / "etl.py"
    path.write_text(path.read_text().replace('"etl"', '"etl_v2"'))


def _delete_dlt_table(s):
    path = s.root / "schemas" / "shop.schema.yaml"
    text = path.read_text()
    path.write_text(text[: text.index("  orders__items:")] + text[text.index("settings:"):])


def _delete_chart(s):
    (s.root / "bi" / "chart.yml").unlink()


def _change_dataset(s):
    config = s.root / ".puxti.yml"
    config.write_text(config.read_text().replace("raw_shop", "other"))


@pytest.mark.parametrize("change", [
    _repoint_model, _delete_model, _delete_source, _change_identifier, _edit_view,
    _delete_view, _drop_prisma_relation, _delete_prisma_model, _reverse_dag, _rename_dag,
    _delete_dlt_table, _change_dataset, _delete_chart,
], ids=lambda f: f.__name__.strip("_"))
def test_rescan_equals_a_fresh_scan(stack, change):
    _scan(stack)
    before = _edges(stack)
    change(stack)
    _scan(stack)
    rescanned = _edges(stack)
    assert before - rescanned, "the change removes no edge, so this proves nothing"

    stack.db = stack.root / "fresh.db"
    _scan(stack)
    assert rescanned == _edges(stack)


def test_deleted_model_leaves_impact_but_keeps_its_definition(stack):
    _scan(stack)
    report = "model.shop.order_report"
    assert report in stack.impact("model.shop.orders")
    with sqlite3.connect(stack.db) as db:
        db.execute(
            "INSERT INTO definitions (id, entity_id, description, version, created_by, created_at)"
            " VALUES ('d', ?, 'text', 1, 'user_created', '2026-01-01')", (report,),
        )
    _delete_model(stack)
    assert "Removed 1 lineage edge(s)" in _scan(stack)
    assert report not in stack.impact("model.shop.orders")
    assert stack.rows("SELECT entity_id FROM definitions") == [(report,)]
    assert "Removed" not in _scan(stack)


def test_another_dbt_project_in_the_graph_keeps_its_lineage(shop):  # noqa: F811
    _scan(shop)
    first = {e for e in _edges(shop) if e[0].startswith(("model.shop.", "source.shop."))}
    assert first
    path = shop.root / "dbt" / "target" / "manifest.json"
    path.write_text(
        path.read_text().replace("model.shop.", "model.other.")
        .replace("source.shop.", "source.other.")
        .replace('"project_name": "shop"', '"project_name": "other"')
    )
    _scan(shop)
    assert first <= _edges(shop)


def test_dbt_manifest_without_a_project_name_drops_only_what_it_scanned(shop):  # noqa: F811
    _manifest(shop, lambda m: m["metadata"].pop("project_name"))
    _scan(shop)
    before = _edges(shop)
    _delete_model(shop)
    _scan(shop)
    assert _edges(shop) == before


@pytest.mark.parametrize("folder, connector", [
    ("views", "sql_views"), ("dags", "airflow"), ("bi", "bi"),
])
def test_a_connector_that_finds_nothing_keeps_its_lineage(stack, folder, connector):
    _scan(stack)
    before = _edges(stack)
    (stack.root / folder).rename(stack.root / "moved")
    assert f"{connector} found no entities" in _scan(stack)
    assert _edges(stack) == before


def test_a_connector_that_never_found_anything_does_not_warn(stack):
    for file in (stack.root / "views").iterdir():
        file.unlink()
    assert "found no entities" not in _scan(stack)


def _add_view_on_prisma(s):
    (s.root / "views" / "u.sql").write_text(
        'create view public.u as select id from "Post";'
    )


def test_links_into_a_connector_that_finds_nothing_are_kept(stack):
    _add_view_on_prisma(stack)
    _scan(stack)
    before = _edges(stack)
    link = ("view.public.u", "table.prisma.Post", "sql_views", "depends_on")
    assert link in before
    schema = stack.root / "prisma" / "schema.prisma"
    text = schema.read_text()
    schema.write_text('generator client {\n  provider = "prisma-client-js"\n}\n')
    out = _scan(stack)
    assert "prisma found no entities" in out
    assert before <= _edges(stack)
    # Back again without Post: the reference is gone for good, and so is the link.
    schema.write_text(text[: text.index("model Post")])
    _scan(stack)
    assert link not in _edges(stack)


def test_empty_dbt_manifest_keeps_links_from_views_and_specs(stack):
    _scan(stack)
    before = _edges(stack)
    _manifest(stack, lambda m: m.update(nodes={}, sources={}))
    assert "dbt found no entities" in _scan(stack)
    assert before <= _edges(stack)


def test_scanning_views_without_dbt_keeps_and_reports_their_links(stack):
    config = stack.root / ".puxti.yml"
    config.write_text(
        f"version: 1\nconnectors:\n  sql_views:\n    project_dir: {stack.root}\n"
        "    views_dir: views\n"
    )
    result, _ = stack.run("scan", "--dbt-project-dir", str(stack.root / "dbt"))
    assert result.exit_code == 0, result.output
    link = ("view.public.v", "model.shop.stg_orders", "sql_views", "depends_on")
    assert link in _edges(stack)
    out = _scan(stack)
    assert link in _edges(stack)
    assert "`analytics.stg_orders`" in out and "not owned by any configured connector" in out
    # A reference the view itself dropped is not kept once nothing is unresolved.
    (stack.root / "views" / "v.sql").write_text("create view public.v as select 1 as id;")
    _scan(stack)
    assert link not in _edges(stack)


def test_shared_dbt_package_keeps_its_lineage(shop):  # noqa: F811
    """Two projects install `pkg`; one removes it."""
    path = shop.root / "dbt" / "target" / "manifest.json"
    original = path.read_text()
    package = {
        "model.pkg.a": {"resource_type": "model", "name": "a", "depends_on": {"nodes": []},
                        "original_file_path": "models/a.sql"},
        "model.pkg.b": {"resource_type": "model", "name": "b",
                        "depends_on": {"nodes": ["model.pkg.a"]},
                        "original_file_path": "models/b.sql"},
    }

    def with_package(text):
        manifest = json.loads(text)
        manifest["nodes"].update(package)
        return json.dumps(manifest)

    path.write_text(with_package(
        original.replace(".shop.", ".other.").replace('"project_name": "shop"',
                                                      '"project_name": "other"')))
    _scan(shop)
    path.write_text(with_package(original))
    _scan(shop)
    path.write_text(original)
    _scan(shop)
    assert ("model.pkg.b", "model.pkg.a", "dbt", "depends_on") in _edges(shop)


def test_broken_view_file_is_named(stack, caplog):
    _scan(stack)
    (stack.root / "views" / "v.sql").write_text("create view public.v as select from (((")
    _scan(stack)
    assert "v.sql" in caplog.text
