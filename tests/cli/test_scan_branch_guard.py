"""`puxti scan` refuses to write to a shared Postgres graph from a branch other
than the base branch (issue #107).

Runs the real CLI in a real git repository. The graph is a SQLite file reported
as "shared", so a scan the guard lets through writes as it would to Postgres."""

import os
import subprocess
from unittest.mock import patch

import pytest

from puxti.cli import app
from puxti.connectors.airflow import AirflowConnector
from puxti.connectors.dbt import DbtConnector
from puxti.core.graph_postgres import PostgresKnowledgeGraph
from tests.cli._helpers import plain, runner
from tests.cli.test_scan_if_changed import Harness


def git(cwd, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(cwd, message: str) -> None:
    git(cwd, "commit", "--quiet", "--allow-empty", "-m", message)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    """Keep the developer's git config (signing, hooks) out of the tests, and
    stop git from finding a repository above tmp_path."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """tmp_path as a git repository on main with one commit, holding the
    harness's dbt project, as the working directory."""
    git(tmp_path, "init", "--quiet", "--initial-branch=main")
    commit(tmp_path, "init")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def out(result) -> str:
    """Output without ANSI codes and with Rich's line wrapping undone, so
    assertions hold at any terminal width and temp path length."""
    return " ".join(plain(result.output).split())


def shared(h: Harness, *args: str):
    with patch("puxti.cli.scan.graph_kind", return_value="shared"):
        return h.invoke(*args)


def test_feature_branch_against_shared_graph_exits_1_without_writing(tmp_path, repo):
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 1
    text = out(result)
    assert "refusing to scan from branch 'feat/x'" in text
    assert "--allow-branch" in text
    assert h.scans == 0
    assert not h.db_path.exists()


def test_base_branch_scans_as_today(tmp_path, repo):
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 0, result.output
    assert h.scans == 1


def test_allow_branch_overrides(tmp_path, repo):
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    result = shared(h, "--allow-branch")
    assert result.exit_code == 0, result.output
    assert h.scans == 1


@pytest.mark.parametrize("args", [("--dry-run",), ("--if-changed", "--dry-run")])
def test_dry_run_is_allowed_from_feature_branch(tmp_path, repo, args):
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    result = shared(h, *args)
    assert "refusing" not in out(result)
    assert result.exit_code in (0, 3), result.output
    assert h.scans == 0


def test_if_changed_on_feature_branch_skips_an_up_to_date_graph(tmp_path, repo):
    h = Harness(tmp_path)
    assert shared(h, "--if-changed").exit_code == 0
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    result = shared(h, "--if-changed")
    assert result.exit_code == 0, result.output
    assert "No changes since the last scan" in out(result)
    assert h.scans == 1


def test_if_changed_on_feature_branch_refuses_a_stale_graph_without_writing(tmp_path, repo):
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    result = shared(h, "--if-changed")
    assert result.exit_code == 1
    assert "refusing" in out(result)
    assert h.scans == 0
    assert not h.db_path.exists()


def test_base_branch_from_puxti_yml(tmp_path, repo):
    (repo / ".puxti.yml").write_text("version: 1\nconnectors:\n  dbt:\n    base_branch: develop\n")
    h = Harness(tmp_path)
    refused = shared(h)
    assert refused.exit_code == 1
    assert "refreshed from develop" in out(refused)

    git(repo, "checkout", "--quiet", "-b", "develop")
    assert shared(h).exit_code == 0


def test_empty_base_branch_in_puxti_yml_means_main(tmp_path, repo):
    (repo / ".puxti.yml").write_text("version: 1\nconnectors:\n  dbt:\n    base_branch:\n")
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 0, result.output
    assert h.scans == 1


def test_detached_head_at_origin_base_counts_as_base(tmp_path, repo):
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
    git(repo, "checkout", "--quiet", "--detach")
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 0, result.output
    assert h.scans == 1


def test_detached_head_behind_origin_base_counts_as_base(tmp_path, repo):
    """main moved on while the CI job was queued."""
    queued = git(repo, "rev-parse", "HEAD")
    commit(repo, "merged later")
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
    git(repo, "checkout", "--quiet", "--detach", queued)
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 0, result.output


def test_detached_head_off_origin_base_is_refused(tmp_path, repo):
    """A pull request build: a commit origin/main does not contain."""
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
    commit(repo, "pr")
    git(repo, "checkout", "--quiet", "--detach")
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 1
    assert "detached HEAD" in out(result)
    assert h.scans == 0


def test_detached_head_without_origin_base_says_it_is_not_fetched(tmp_path, repo):
    git(repo, "checkout", "--quiet", "--detach")
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 1
    assert "origin/main not fetched" in out(result)


def test_project_repo_is_checked_not_the_working_directory(
    tmp_path, repo, tmp_path_factory, monkeypatch
):
    """Run from a directory outside any repository, with the dbt project in a
    repository on a feature branch."""
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    outside = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.chdir(outside)
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 1
    assert "refusing to scan from branch 'feat/x'" in out(result)


def other_repo(tmp_path_factory, branch: str):
    """A second repository, checked out on `branch`, with a dags/ folder."""
    path = tmp_path_factory.mktemp("airflow")
    git(path, "init", "--quiet", "--initial-branch=main")
    commit(path, "init")
    if branch != "main":
        git(path, "checkout", "--quiet", "-b", branch)
    (path / "dags").mkdir()
    return path


@pytest.mark.parametrize(("branch", "exit_code"), [("feat/dags", 1), ("main", 0)])
def test_airflow_dags_repo_is_checked(tmp_path, repo, tmp_path_factory, branch, exit_code):
    """Airflow reads dags_dir and has no project_dir: its repository is the one
    checked, not the working directory's."""
    dags = other_repo(tmp_path_factory, branch) / "dags"
    h = Harness(tmp_path)
    h.connectors = lambda: [
        DbtConnector({"project_dir": str(h.project)}),
        AirflowConnector({"dags_dir": str(dags)}),
    ]
    result = shared(h)
    assert result.exit_code == exit_code, result.output
    if exit_code:
        assert "refusing to scan from branch 'feat/dags'" in out(result)
        assert not h.db_path.exists()


def test_git_dir_from_a_hook_does_not_redirect_the_check(
    tmp_path, repo, tmp_path_factory, monkeypatch
):
    """Run from a git hook of a repository on main (git sets GIT_DIR), with the
    project's repository on a feature branch."""
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    hook_repo = other_repo(tmp_path_factory, "main")
    monkeypatch.setenv("GIT_DIR", str(hook_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(hook_repo))
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 1
    assert "refusing to scan from branch 'feat/x'" in out(result)


def test_outside_git_repository_warns_and_scans(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    h = Harness(tmp_path)
    result = shared(h)
    assert result.exit_code == 0, result.output
    assert "is not in a git repository" in out(result)
    assert h.scans == 1


def test_git_runs_untranslated_in_the_project_repository(tmp_path, repo, monkeypatch):
    """"not a git repository" is matched in git's stderr, which a translated
    locale would change."""
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    real_run = subprocess.run
    envs = []

    def spy(cmd, *args, **kwargs):
        if cmd[0] == "git" and "cwd" in kwargs:  # the guard's calls; git_state uses -C
            envs.append(kwargs.get("env") or {})
        return real_run(cmd, *args, **kwargs)

    h = Harness(tmp_path)
    with patch("puxti.cli.scan.subprocess.run", side_effect=spy):
        assert shared(h).exit_code == 0
    assert envs
    assert all(e.get("LC_ALL") == "C" and "GIT_DIR" not in e for e in envs)


def test_missing_git_refuses(tmp_path, repo):
    h = Harness(tmp_path)
    with patch("puxti.cli.scan.subprocess.run", side_effect=FileNotFoundError("git")):
        result = shared(h)
    assert result.exit_code == 1
    assert "git is not installed" in out(result)
    assert h.scans == 0


def test_git_refusing_the_repository_refuses(tmp_path, repo):
    """A safe.directory refusal is not "not a git repository"."""
    refused = subprocess.CompletedProcess(
        args=[], returncode=128, stdout="",
        stderr="fatal: detected dubious ownership in repository at '/x'\n",
    )
    h = Harness(tmp_path)
    with patch("puxti.cli.scan.subprocess.run", return_value=refused):
        result = shared(h)
    assert result.exit_code == 1
    assert "dubious ownership" in out(result)
    assert h.scans == 0


def test_sqlite_graph_is_not_guarded(tmp_path, repo):
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    result = h.invoke()
    assert result.exit_code == 0, result.output
    assert h.scans == 1


def test_postgres_graph_is_shared(tmp_path, repo):
    """Without the graph_kind patch: a Postgres DSN is guarded, and refused before
    any connection is attempted."""
    git(repo, "checkout", "--quiet", "-b", "feat/x")
    h = Harness(tmp_path)
    with (
        patch("puxti.cli.scan.KnowledgeGraph",
              side_effect=lambda: PostgresKnowledgeGraph("postgresql://unused/db")),
        patch("puxti.cli.scan.build_configured_connectors",
              side_effect=lambda *_a, **_k: h.connectors()),
    ):
        result = runner.invoke(app, ["scan"])
    assert result.exit_code == 1
    assert "refusing" in out(result)
