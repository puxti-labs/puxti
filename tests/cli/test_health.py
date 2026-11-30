"""`puxti health` — connectivity checks for all configured services."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from puxti.cli import app
from puxti.llm import LLMAuthError, LLMBillingError
from tests.cli._helpers import plain, runner


def test_health_shows_help():
    result = runner.invoke(app, ["health", "--help"])
    assert result.exit_code == 0


# ── health ────────────────────────────────────────────────────────────────────

def _make_ok_backend() -> MagicMock:
    backend = MagicMock()
    backend.provider = "anthropic"
    backend.key_configured = True
    backend.auth_check = AsyncMock()
    return backend


def test_health_all_ok():
    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_dbt = MagicMock()
    mock_dbt.health_check = AsyncMock(return_value=True)

    mock_backend = _make_ok_backend()

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.DbtConnector", return_value=mock_dbt),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = "/some/dbt"
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-test"

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 0
    assert "Knowledge Graph" in result.output
    assert "Anthropic" in result.output
    assert "dbt" in result.output


def test_health_anthropic_invalid_key_exits_nonzero():
    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_backend = _make_ok_backend()
    mock_backend.auth_check = AsyncMock(side_effect=LLMAuthError(
        "Anthropic API key is invalid or expired. Check ANTHROPIC_API_KEY."
    ))

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-bad"

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "invalid" in result.output.lower()


def test_health_anthropic_credit_error_exits_nonzero():
    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_backend = _make_ok_backend()
    mock_backend.auth_check = AsyncMock(side_effect=LLMBillingError(
        "Anthropic API credit balance is too low."
    ))

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-real-but-broke"

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "credit balance" in result.output.lower()


def test_health_anthropic_not_configured_exits_nonzero():
    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_backend = _make_ok_backend()
    mock_backend.key_configured = False

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "ANTHROPIC_API_KEY" in result.output


def test_health_graph_not_initialised_shows_dash():
    mock_backend = _make_ok_backend()
    mock_backend.key_configured = False

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.DEFAULT_DB_PATH") as mock_path,
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_path.exists.return_value = False
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""

        result = runner.invoke(app, ["health"])

    assert "Knowledge Graph" in result.output


def test_health_dbt_not_configured_shows_dash():
    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_backend = _make_ok_backend()

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-test"

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 0
    assert "not configured" in result.output


def test_health_airflow_dags_dir_ok(tmp_path):
    from puxti.workspace import ConnectorConfig, WorkspaceConfig

    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_dbt = MagicMock()
    mock_dbt.health_check = AsyncMock(return_value=True)

    mock_airflow = MagicMock()
    mock_airflow.health_check = AsyncMock(return_value=True)

    mock_backend = _make_ok_backend()

    ws = WorkspaceConfig(
        dbt=ConnectorConfig(project_dir="/some/dbt"),
        airflow=ConnectorConfig(project_dir=str(tmp_path), extras={"dags_dir": "dags"}),
    )

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.DbtConnector", return_value=mock_dbt),
        patch("puxti.cli.health.AirflowConnector", return_value=mock_airflow),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli.health._load_workspace", return_value=ws),
    ):
        mock_settings.dbt_project_dir = "/some/dbt"
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-test"
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert "Airflow dags dir" in result.output
    assert "✓" in result.output or "Airflow dags dir" in result.output


def test_health_airflow_dags_dir_missing_exits_nonzero(tmp_path):
    from puxti.workspace import ConnectorConfig, WorkspaceConfig

    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_dbt = MagicMock()
    mock_dbt.health_check = AsyncMock(return_value=True)

    mock_airflow = MagicMock()
    mock_airflow.health_check = AsyncMock(return_value=False)

    mock_backend = _make_ok_backend()

    ws = WorkspaceConfig(
        dbt=ConnectorConfig(project_dir="/some/dbt"),
        airflow=ConnectorConfig(project_dir=str(tmp_path), extras={"dags_dir": "dags"}),
    )

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.DbtConnector", return_value=mock_dbt),
        patch("puxti.cli.health.AirflowConnector", return_value=mock_airflow),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli.health._load_workspace", return_value=ws),
    ):
        mock_settings.dbt_project_dir = "/some/dbt"
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-test"
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "not found" in result.output


def test_health_airflow_not_configured_shows_dash():
    from puxti.workspace import ConnectorConfig, WorkspaceConfig

    mock_graph = MagicMock()
    mock_graph.connect = AsyncMock()
    mock_graph.close = AsyncMock()

    mock_dbt = MagicMock()
    mock_dbt.health_check = AsyncMock(return_value=True)

    mock_backend = _make_ok_backend()

    ws = WorkspaceConfig(dbt=ConnectorConfig(project_dir="/some/dbt"))

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.KnowledgeGraph", return_value=mock_graph),
        patch("puxti.cli.health.DbtConnector", return_value=mock_dbt),
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli.health._load_workspace", return_value=ws),
    ):
        mock_settings.dbt_project_dir = "/some/dbt"
        mock_settings.database_url = ""
        mock_settings.anthropic_api_key = "sk-ant-test"
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert "not configured" in result.output


def test_health_reports_llm_config_error():
    """Incomplete provider config surfaces as a failing health line."""
    from puxti.llm import LLMConfigError

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.cli.health.get_backend",
              side_effect=LLMConfigError("LLM_MODEL is required when LLM_PROVIDER='mistral'")),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "LLM_MODEL" in result.output


def test_health_labels_non_anthropic_provider():
    mock_backend = _make_ok_backend()
    mock_backend.provider = "mistral"

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""

        result = runner.invoke(app, ["health"])

    # plain() — Rich bolds parentheses when FORCE_COLOR is present (CI)
    assert "LLM API key (mistral)" in plain(result.output)


def test_health_checks_prisma_and_sql_views_when_configured(tmp_path):
    """Configured prisma/sql_views connectors get their own health lines."""
    from puxti.workspace import ConnectorConfig, WorkspaceConfig

    schema = tmp_path / "prisma" / "schema.prisma"
    schema.parent.mkdir()
    schema.write_text("model User { id Int @id }\n")
    views = tmp_path / "db" / "views"
    views.mkdir(parents=True)

    ws = WorkspaceConfig(
        prisma=ConnectorConfig(project_dir=str(tmp_path)),
        sql_views=ConnectorConfig(project_dir=str(tmp_path), extras={"views_dir": "db/views"}),
    )

    mock_backend = _make_ok_backend()

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli._shared.load_workspace", return_value=ws),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert "Prisma schema" in plain(result.output)
    assert "SQL views dir" in plain(result.output)


def test_health_fails_when_prisma_schema_missing(tmp_path):
    from puxti.workspace import ConnectorConfig, WorkspaceConfig

    ws = WorkspaceConfig(prisma=ConnectorConfig(project_dir=str(tmp_path)))
    mock_backend = _make_ok_backend()

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli._shared.load_workspace", return_value=ws),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert result.exit_code == 1
    assert "schema.prisma not found" in plain(result.output)


def test_health_silent_for_unconfigured_prisma_and_sql_views():
    """No prisma/sql_views section in .puxti.yml → no lines about them."""
    from puxti.workspace import WorkspaceConfig

    mock_backend = _make_ok_backend()

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.cli.health.get_backend", return_value=mock_backend),
        patch("puxti.cli._shared.load_workspace", return_value=WorkspaceConfig()),
    ):
        mock_settings.dbt_project_dir = None
        mock_settings.database_url = ""
        mock_settings.github_token = None

        result = runner.invoke(app, ["health"])

    assert "Prisma" not in result.output
    assert "SQL views" not in result.output


# ── Knowledge Graph freshness ─────────────────────────────────────────────────


def _health_against_real_graph(tmp_path, edit_after_scan: bool, kind: str = "local",
                               unbuilt: bool = False, run_extra: dict | None = None,
                               before_health=None):
    """Run `puxti health` on a real dbt project and a real SQLite graph that
    holds the scan run a completed scan of that project would record.
    `run_extra` adds ScanRun fields; `before_health(tmp_path, project)` runs
    after seeding, before health."""
    import asyncio
    import json

    from puxti.connectors.dbt import DbtConnector
    from puxti.core.graph import SqliteKnowledgeGraph
    from puxti.core.staleness import fingerprint_all
    from puxti.models import Entity, EntityType, ScanRun
    from tests.core.test_staleness import MANIFEST, _dbt_project

    project = _dbt_project(tmp_path)
    db_path = tmp_path / "graph.db"

    async def seed():
        graph = SqliteKnowledgeGraph(db_path)
        await graph.connect()
        await graph.upsert_entity(Entity(
            id="model.shop.orders", name="orders", type=EntityType.MODEL,
            source_connector="dbt", project="shop",
        ))
        [(connector, fp)] = fingerprint_all([DbtConnector({"project_dir": str(project)})])
        await graph.record_scan_run(ScanRun(
            connector="dbt", source=fp.source, project="shop", fingerprint=fp.digest,
            **(run_extra or {}),
        ))
        await graph.close()

    asyncio.run(seed())
    if before_health is not None:
        before_health(tmp_path, project)
    if unbuilt:
        (project / "target" / "manifest.json").unlink()
    if edit_after_scan:
        (project / "target" / "manifest.json").write_text(json.dumps({**MANIFEST, "sources": {
            "source.shop.raw.orders": {"resource_type": "source", "name": "orders"},
        }}))

    with (
        patch("puxti.cli.health.settings") as mock_settings,
        patch("puxti.core.graph.DEFAULT_DB_PATH", db_path),
        patch("puxti.core.graph.KnowledgeGraph", side_effect=lambda: SqliteKnowledgeGraph(db_path)),
        patch("puxti.cli.health.get_backend", return_value=_make_ok_backend()),
        patch("puxti.cli.health.graph_kind", return_value=kind),
    ):
        mock_settings.dbt_project_dir = str(project)
        mock_settings.database_url = ""
        return runner.invoke(app, ["health"])


def test_health_reports_an_up_to_date_graph(tmp_path):
    result = _health_against_real_graph(tmp_path, edit_after_scan=False)
    assert result.exit_code == 0, result.output
    assert "Knowledge Graph up to date" in plain(result.output)
    assert "scanned " in plain(result.output)


def test_health_warns_on_a_stale_graph_without_failing(tmp_path):
    result = _health_against_real_graph(tmp_path, edit_after_scan=True)
    out = plain(result.output)
    # A warning only: CI gates on staleness with `scan --if-changed --dry-run`.
    assert result.exit_code == 0, out
    assert "Knowledge Graph stale: run puxti scan" in out
    assert "dbt: changed since the last scan" in out


def test_health_never_suggests_a_scan_into_a_shared_graph(tmp_path):
    # A branch that differs from the team's graph is expected, and a scan from
    # it would write the branch into the shared reference.
    result = _health_against_real_graph(tmp_path, edit_after_scan=True, kind="shared")
    out = plain(result.output)
    assert result.exit_code == 0, out
    assert "Knowledge Graph (shared) differs from these files" in out
    assert "puxti scan" not in out
    assert "dbt: changed since the last scan" in out


def test_health_says_when_it_cannot_compare(tmp_path):
    result = _health_against_real_graph(tmp_path, edit_after_scan=False, unbuilt=True)
    out = plain(result.output)
    assert "Knowledge Graph freshness: cannot compare" in out
    assert "dbt: inputs cannot be fingerprinted" in out
    assert "up to date" not in out


# ── the scanned commit and separate reasons (#108) ───────────────────────────


def _parts(tmp_path):
    from puxti.connectors.dbt import DbtConnector
    from puxti.core.staleness import fingerprint_all

    [(_, fp)] = fingerprint_all([DbtConnector({"project_dir": str(tmp_path / "shop")})])
    return {
        "inputs_digest": fp.inputs_digest, "settings_digest": fp.settings_digest,
        "puxti_version": fp.puxti_version,
    }


def _repo_at_scan(tmp_path, project):
    """Commit the workspace, point origin/main at it, and return the commit."""
    from tests.core.test_git_state import git, init_repo

    (tmp_path / ".gitignore").write_text("graph.db*\nshop/target/\n")
    head = init_repo(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/main", head)
    return head


def test_health_names_the_commit_the_graph_describes(tmp_path):
    result = _health_against_real_graph(
        tmp_path, edit_after_scan=False,
        run_extra={"git_commit": "abc1234" + "0" * 33, "git_branch": "main"},
    )
    out = plain(result.output)
    assert "Knowledge Graph up to date" in out
    assert "graph describes main@abc1234" in out
    # A local graph is not compared with a base branch.
    assert "origin/" not in out


def test_health_without_a_recorded_commit_names_none(tmp_path):
    out = plain(_health_against_real_graph(tmp_path, edit_after_scan=False).output)
    assert "graph describes" not in out


def test_health_says_the_shared_base_moved_past_the_graph(tmp_path):
    from tests.core.test_git_state import commit_all, git

    commits = {}

    def scanned_then_main_moves(root, project):
        commits["scanned"] = _repo_at_scan(root, project)
        (project / "models" / "orders.sql").write_text("select 2 as order_id")
        git(root, "update-ref", "refs/remotes/origin/main", commit_all(root))

    # The run records the commit the scan read, which the callback creates.
    result = _health_against_real_graph(
        tmp_path, edit_after_scan=False, kind="shared",
        before_health=lambda root, project: _record_commit(root, project, scanned_then_main_moves),
    )
    out = plain(result.output)
    assert result.exit_code == 0, out
    assert f"graph describes main@{commits['scanned'][:7]}" in out
    assert "origin/main has moved past the graph: CI has not rescanned" in out
    assert "local changes are not in it" not in out


def test_health_says_a_shared_graph_at_the_base_differs_only_here(tmp_path):
    def branch_edit(root, project):
        _repo_at_scan(root, project)
        (project / "models" / "orders.sql").write_text("select 3 as order_id")

    result = _health_against_real_graph(
        tmp_path, edit_after_scan=False, kind="shared",
        before_health=lambda root, project: _record_commit(root, project, branch_edit),
    )
    out = plain(result.output)
    assert "Knowledge Graph (shared) differs from these files: local changes are not in it" in out
    assert "the graph is at origin/main: any difference is in this checkout" in out
    assert "dbt: files changed since the last scan" in out


def test_health_with_an_unknown_base_does_not_blame_local_changes(tmp_path):
    from tests.core.test_git_state import init_repo

    def no_origin(root, project):
        (root / ".gitignore").write_text("graph.db*\nshop/target/\n")
        init_repo(root)  # no origin/main to compare with
        (project / "models" / "orders.sql").write_text("select 3 as order_id")

    result = _health_against_real_graph(
        tmp_path, edit_after_scan=False, kind="shared",
        before_health=lambda root, project: _record_commit(root, project, no_origin),
    )
    out = plain(result.output)
    assert "Knowledge Graph (shared) differs from these files" in out
    assert "local changes are not in it" not in out


def _record_commit(root, project, make_repo):
    """Run `make_repo`, then stamp the graph's run with the commit it scanned
    (origin/main before any later commit), as CI's scan would have."""
    import asyncio

    from puxti.core.graph import SqliteKnowledgeGraph
    from tests.core.test_git_state import git

    parts = _parts(root)  # the files as scanned, before make_repo edits them
    make_repo(root, project)
    first = git(root, "rev-list", "--max-parents=0", "HEAD")

    async def stamp():
        graph = SqliteKnowledgeGraph(root / "graph.db")
        await graph.connect()
        run = await graph.get_last_project_scan_run("dbt", "shop")
        await graph.record_scan_run(run.model_copy(update={
            "id": "stamped", "git_commit": first, "git_branch": "main",
            "scanned_at": run.scanned_at + timedelta(seconds=1),
            **parts,
        }))
        await graph.close()

    asyncio.run(stamp())


def test_health_shows_a_version_difference_on_a_shared_graph_as_a_note(tmp_path):
    def as_older_puxti(root, project):
        import asyncio

        from puxti.core.graph import SqliteKnowledgeGraph

        async def stamp():
            graph = SqliteKnowledgeGraph(root / "graph.db")
            await graph.connect()
            run = await graph.get_last_project_scan_run("dbt", "shop")
            with patch("puxti.core.staleness.__version__", "0.0.1"):
                from puxti.connectors.dbt import DbtConnector
                from puxti.core.staleness import fingerprint_all

                [(_, fp)] = fingerprint_all([DbtConnector({"project_dir": str(project)})])
            await graph.record_scan_run(run.model_copy(update={
                "id": "older", "scanned_at": run.scanned_at + timedelta(seconds=1),
                "fingerprint": fp.digest, "inputs_digest": fp.inputs_digest,
                "settings_digest": fp.settings_digest, "puxti_version": "0.0.1",
            }))
            await graph.close()

        asyncio.run(stamp())

    shared = plain(_health_against_real_graph(
        tmp_path / "s", edit_after_scan=False, kind="shared", before_health=as_older_puxti,
    ).output)
    assert "Knowledge Graph up to date" in shared
    assert "dbt: scanned with puxti 0.0.1, this is puxti " in shared

    local = plain(_health_against_real_graph(
        tmp_path / "l", edit_after_scan=False, before_health=as_older_puxti,
    ).output)
    assert "Knowledge Graph stale: run puxti scan" in local
    assert "dbt: scanned with puxti 0.0.1, this is puxti " in local
