"""Which git commit a scan read, and whether the base branch has moved past it.

Git is advisory here. Every call runs git with an argument list (never a
shell), with a timeout and without optional locks, and any failure (no git,
not a repository, a timeout) reads as "unknown", so a scan, an MCP call or
`puxti health` never fails over it.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Seconds each git call may take before it counts as unknown.
GIT_TIMEOUT_SECONDS = 5.0

# A commit or branch read back from the graph is data someone else wrote (on a
# shared graph, anyone who can write to the database). It reaches git and the
# agent's context, so only a full hex object name and a plain ref name pass:
# neither can become a git option or carry instructions to the agent.
_COMMIT_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_BRANCH_RE = re.compile(r"[A-Za-z0-9._/+-]{1,255}")


def valid_commit(commit: str | None) -> str | None:
    """`commit` when it is a full hex object name, else None."""
    return commit if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit) else None


def valid_branch(branch: str | None) -> str | None:
    """`branch` when it is a plain ref name (no option, no `..`), else None."""
    if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch):
        return None
    if branch.startswith(("-", "/", ".")) or branch.endswith(("/", ".", ".lock")) or ".." in branch:
        return None
    return branch


# Variables that tie git to one particular repository: `git rev-parse
# --local-env-vars`, which git itself clears before it enters a submodule.
# Git sets GIT_DIR when it runs a hook, and `git -c` passes its settings on
# through GIT_CONFIG_PARAMETERS, so `puxti scan` run from a hook would
# otherwise read the hook's repository instead of the project's.
GIT_LOCATION_VARS = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
# The GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n> pairs GIT_CONFIG_COUNT counts.
_GIT_CONFIG_PAIR_RE = re.compile(r"GIT_CONFIG_(KEY|VALUE)_\d+")


def git_env() -> dict[str, str]:
    """The current environment without the variables that tie git to one
    repository, so git run in a directory reads the repository holding that
    directory, whatever repository a calling hook or `git -c` pointed at."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in GIT_LOCATION_VARS and not _GIT_CONFIG_PAIR_RE.fullmatch(k)
    }


@dataclass(frozen=True)
class GitCheckout:
    commit: str
    branch: str | None  # None on a detached HEAD


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), *args],
            env=git_env(),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("git %s failed in %s: %s", args[0] if args else "", cwd, exc)
        return None


def _out(cwd: Path, *args: str) -> str | None:
    proc = _git(cwd, *args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _directory(path: Path) -> Path | None:
    directory = path if path.is_dir() else path.parent
    return directory if directory.is_dir() else None


def checkout_commit(paths: list[str | Path]) -> GitCheckout | None:
    """The commit HEAD points at in the repository holding `paths` (the files
    or folders a scan read), with its branch. None outside a repository, when
    the paths span repositories, or when anything under them differs from
    that commit (staged, unstaged or untracked and not ignored): the scan then
    read no commit."""
    if not paths:
        return None
    try:
        resolved = [Path(p).resolve() for p in paths]
        cwd = _directory(resolved[0])
    except (OSError, RuntimeError):
        return None
    if cwd is None:
        return None
    root = _out(cwd, "rev-parse", "--show-toplevel")
    if root is None:
        return None
    for path in resolved[1:]:
        other = _directory(path)
        if other is None or _out(other, "rev-parse", "--show-toplevel") != root:
            return None
    head = _head(cwd)
    if head[0] is None:
        return None
    status = _git(
        cwd, "status", "--porcelain", "--untracked-files=all", "--", *(str(p) for p in resolved)
    )
    if status is None or status.returncode != 0 or status.stdout.strip():
        return None
    # A checkout or commit during the status check would pair one commit with
    # another branch, or a clean status with a commit it was not taken at.
    if _head(cwd) != head:
        return None
    commit = valid_commit(head[0])
    if commit is None:
        return None
    return GitCheckout(commit=commit, branch=valid_branch(head[1]))


def _head(cwd: Path) -> tuple[str | None, str | None]:
    """HEAD's commit and branch (None on a detached HEAD)."""
    return (
        _out(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"),
        _out(cwd, "symbolic-ref", "--quiet", "--short", "HEAD"),
    )


def head(path: str | Path) -> tuple[str | None, str | None] | None:
    """HEAD's commit and branch in the repository holding `path`; None when
    `path` is not a directory or file that exists."""
    try:
        cwd = _directory(Path(path).resolve())
    except (OSError, RuntimeError):
        return None
    return None if cwd is None else _head(cwd)


def base_moved(commit: str | None, branch: str | None, path: str | Path | None) -> bool | None:
    """Whether `origin/<branch>`, as last fetched into the repository holding
    `path`, has moved past `commit`. True when `commit` is a strict ancestor
    of it; False when it points at `commit`; None when that cannot be told:
    no commit or branch, no such remote branch, the commit not fetched here,
    or a remote branch behind or diverged from it."""
    if not commit or not branch or path is None:
        return None
    if valid_commit(commit) is None or valid_branch(branch) is None:
        return None
    try:
        cwd = _directory(Path(path).resolve())
    except (OSError, RuntimeError):
        return None
    if cwd is None:
        return None
    ref = f"refs/remotes/origin/{branch}^{{commit}}"
    remote = _out(cwd, "rev-parse", "--verify", "--quiet", ref)
    if remote is None:
        return None
    if remote == commit:
        return False
    ancestor = _git(cwd, "merge-base", "--is-ancestor", commit, remote)
    if ancestor is not None and ancestor.returncode == 0:
        return True
    return None
