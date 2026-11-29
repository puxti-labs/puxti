"""`puxti health` — connectivity checks for all configured services."""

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
                               unbuilt: bool = False):
    """Run `puxti health` on a real dbt project and a real SQLite graph that
    holds the scan run a completed scan of that project would record."""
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
        ))
        await graph.close()

    asyncio.run(seed())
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
