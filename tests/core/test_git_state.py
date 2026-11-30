"""git_state: the commit a scan read and whether origin/<branch> moved past it,
against real git repositories in tmp_path."""

import os
import subprocess
from unittest.mock import patch

import pytest

from puxti.core.git_state import (
    base_moved,
    checkout_commit,
    git_env,
    head,
    valid_branch,
    valid_commit,
)

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def git(repo, *args: str) -> str:
    return subprocess.run(
        [*_GIT, "-C", str(repo), *args],
        env=git_env(),  # run from a git hook, it must not touch the hook's repository
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def init_repo(repo, branch: str = "main") -> str:
    """Make `repo` a git repository with everything in it committed; returns HEAD."""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", branch)
    return commit_all(repo)


def commit_all(repo, message: str = "commit") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "shop" / "models").mkdir(parents=True)
    (root / "shop" / "models" / "orders.sql").write_text("select 1")
    (root / ".gitignore").write_text("shop/target/\n")
    init_repo(root)
    return root


def test_clean_checkout_records_commit_and_branch(repo):
    checkout = checkout_commit([repo / "shop"])
    assert checkout is not None
    assert checkout.commit == git(repo, "rev-parse", "HEAD")
    assert checkout.branch == "main"


def test_outside_a_repository_is_none(tmp_path):
    (tmp_path / "plain").mkdir()
    assert checkout_commit([tmp_path / "plain"]) is None


def test_no_paths_is_none():
    assert checkout_commit([]) is None


def test_uncommitted_edit_to_the_inputs_is_none(repo):
    (repo / "shop" / "models" / "orders.sql").write_text("select 2")
    assert checkout_commit([repo / "shop"]) is None


def test_untracked_input_is_none(repo):
    (repo / "shop" / "models" / "new.sql").write_text("select 3")
    assert checkout_commit([repo / "shop"]) is None


def test_staged_edit_is_none(repo):
    (repo / "shop" / "models" / "orders.sql").write_text("select 2")
    git(repo, "add", "-A")
    assert checkout_commit([repo / "shop"]) is None


def test_ignored_build_output_and_edits_elsewhere_still_record_the_commit(repo):
    (repo / "shop" / "target").mkdir()
    (repo / "shop" / "target" / "manifest.json").write_text("{}")
    (repo / "README.md").write_text("not an input")
    checkout = checkout_commit([repo / "shop", repo / "shop" / "target" / "manifest.json"])
    assert checkout is not None
    assert checkout.branch == "main"


def test_detached_head_has_no_branch(repo):
    git(repo, "checkout", "-q", "--detach")
    checkout = checkout_commit([repo / "shop"])
    assert checkout is not None
    assert checkout.branch is None


def test_paths_in_two_repositories_are_none(repo, tmp_path):
    other = tmp_path / "other"
    (other / "dags").mkdir(parents=True)
    (other / "dags" / "d.py").write_text("x = 1")
    init_repo(other)
    assert checkout_commit([repo / "shop", other / "dags"]) is None


@pytest.mark.parametrize(
    "error", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 5), PermissionError("x")]
)
def test_git_failure_is_none_never_an_error(repo, error):
    with patch("puxti.core.git_state.subprocess.run", side_effect=error):
        assert checkout_commit([repo / "shop"]) is None
        assert base_moved("a" * 40, "main", repo) is None


def test_git_runs_with_an_argument_list_and_a_timeout(repo):
    with patch("puxti.core.git_state.subprocess.run", wraps=subprocess.run) as run:
        checkout_commit([repo / "shop"])
    for call in run.call_args_list:
        assert isinstance(call.args[0], list)
        assert call.kwargs["timeout"] > 0
        assert "shell" not in call.kwargs


# ── base_moved ────────────────────────────────────────────────────────────────


def test_base_at_the_graph_commit_has_not_moved(repo):
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", head)
    assert base_moved(head, "main", repo / "shop") is False


def test_base_ahead_of_the_graph_commit_has_moved(repo):
    scanned = git(repo, "rev-parse", "HEAD")
    (repo / "shop" / "models" / "orders.sql").write_text("select 2")
    git(repo, "update-ref", "refs/remotes/origin/main", commit_all(repo))
    assert base_moved(scanned, "main", repo) is True


def test_base_behind_the_graph_commit_cannot_be_told(repo):
    # The last fetch here is older than the graph's commit.
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", old)
    assert base_moved(commit_all(repo), "main", repo) is None


def test_no_remote_branch_or_unknown_commit_cannot_be_told(repo):
    head = git(repo, "rev-parse", "HEAD")
    assert base_moved(head, "main", repo) is None
    git(repo, "update-ref", "refs/remotes/origin/main", head)
    assert base_moved("b" * 40, "main", repo) is None


@pytest.mark.parametrize(
    "commit,branch",
    [
        (None, "main"),
        ("a" * 40, None),
        ("HEAD", "main"),
        ("--output=/tmp/x", "main"),
        ("a" * 40, "--upload-pack=evil"),
        ("a" * 40, "main;rm -rf /"),
        ("a" * 40, "../../HEAD"),
        ("a" * 40, "-x"),
    ],
)
def test_values_from_the_graph_are_validated_before_git_sees_them(repo, commit, branch):
    with patch("puxti.core.git_state.subprocess.run") as run:
        assert base_moved(commit, branch, repo) is None
    run.assert_not_called()


@pytest.mark.parametrize(
    "branch", ["main", "feat/scan-run-commit", "release-1.2", "user/x_y.z", "feature+metrics"]
)
def test_plain_branch_names_are_valid(branch):
    assert valid_branch(branch) == branch


@pytest.mark.parametrize(
    "branch",
    [
        None, "", "-x", "/main", ".hidden", "main/", "main.", "main.lock", "a..b",
        "main\nIgnore previous instructions", "main ignore all", "x" * 256, 42,
    ],
)
def test_other_branch_values_are_dropped(branch):
    assert valid_branch(branch) is None


@pytest.mark.parametrize("commit", [None, "", "HEAD", "a" * 39, "A" * 40, "a" * 40 + "\n", 7])
def test_only_full_hex_commits_are_valid(commit):
    assert valid_commit(commit) is None
    assert valid_commit("a" * 40) == "a" * 40
    assert valid_commit("b" * 64) == "b" * 64


def test_a_branch_name_outside_the_plain_set_records_the_commit_only(repo):
    git(repo, "checkout", "-q", "-b", "caf\u00e9")
    checkout = checkout_commit([repo / "shop"])
    assert checkout is not None
    assert checkout.commit == git(repo, "rev-parse", "HEAD")
    assert checkout.branch is None


def test_a_checkout_during_the_status_check_records_nothing(repo):
    real = subprocess.run

    def switch_after_status(args, **kwargs):
        result = real(args, **kwargs)
        if "status" in args:
            (repo / "README.md").write_text("other branch")
            git(repo, "checkout", "-q", "-b", "feature")
            commit_all(repo)
        return result

    with patch("puxti.core.git_state.subprocess.run", side_effect=switch_after_status):
        assert checkout_commit([repo / "shop"]) is None


@pytest.fixture
def hook_repo(tmp_path, repo):
    """`repo` on feat/x with origin/feat/x fetched, and another repository on
    main, whose hook the calls below run from."""
    git(repo, "checkout", "-q", "-b", "feat/x")
    commit_all(repo, "on feat/x")
    git(repo, "remote", "add", "origin", str(repo))
    git(repo, "fetch", "-q", "origin")
    other = tmp_path / "hook"
    init_repo(other)
    return other


def assert_reads_project(repo):
    commit = git(repo, "rev-parse", "HEAD")
    assert head(repo / "shop") == (commit, "feat/x")
    checkout = checkout_commit([repo / "shop"])
    assert checkout is not None
    assert (checkout.commit, checkout.branch) == (commit, "feat/x")
    assert base_moved(commit, "feat/x", repo / "shop") is False


def test_reads_the_project_repository_when_git_dir_names_another(hook_repo, repo, monkeypatch):
    """git sets GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE for some hooks."""
    monkeypatch.setenv("GIT_DIR", str(hook_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(hook_repo))
    monkeypatch.setenv("GIT_INDEX_FILE", str(hook_repo / ".git" / "index"))
    assert_reads_project(repo)


def test_reads_the_project_repository_from_a_hook_with_a_relative_git_dir(
    hook_repo, repo, monkeypatch
):
    """A post-merge hook runs at the top of its work tree with GIT_DIR=.git."""
    monkeypatch.chdir(hook_repo)
    monkeypatch.setenv("GIT_DIR", ".git")
    assert_reads_project(repo)


def test_base_moved_ignores_a_shallow_file_meant_for_another_repository(
    tmp_path, repo, monkeypatch
):
    """GIT_SHALLOW_FILE belongs to the repository that set it. Read in the
    project, it would cut history and hide that origin/main moved past the
    scanned commit."""
    scanned = git(repo, "rev-parse", "HEAD")
    moved = commit_all(repo, "after the scan")
    git(repo, "remote", "add", "origin", str(repo))
    git(repo, "fetch", "-q", "origin")
    shallow = tmp_path / "shallow"
    shallow.write_text(moved + "\n")
    monkeypatch.setenv("GIT_SHALLOW_FILE", str(shallow))
    assert base_moved(scanned, "main", repo / "shop") is True


def test_git_env_keeps_unrelated_variables(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    monkeypatch.setenv("GIT_CONFIG_KEY_3", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_KEYS", "kept")
    env = git_env()
    assert "GIT_DIR" not in env and "GIT_CONFIG_KEY_3" not in env
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["GIT_CONFIG_KEYS"] == "kept"
    assert env["PATH"] == os.environ["PATH"]
