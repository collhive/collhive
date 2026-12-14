"""Tests for scripts/check-db-access.py's root-resolution.

Regression test for a real bug: the script used to compute its scan root as
``Path(__file__).resolve().parent.parent`` — always the tree the SCRIPT FILE
lives in, regardless of where it was invoked from. Running the main
checkout's copy of the script from inside a git worktree (or any other
checkout) silently scanned the WRONG tree; the reported violation count had
nothing to do with the code actually under review, and nothing about the
output said so. Found while working from inside a worktree.

The fix: resolve the root via ``git rev-parse --show-toplevel`` run from the
process's actual working directory (so it follows the INVOCATION), falling
back to the old ``__file__``-derived path only when that's not possible (no
git, not a git checkout at all). The output also now always prints the
resolved root, so a wrong tree is visible instead of silent — that's the
actual defect this file's subprocess tests exercise: the printed line must
change when the invocation directory changes, and must match that
directory's real toplevel.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent / "scripts" / "check-db-access.py"
)


def _load_script_module():
    """Import the hyphenated-filename script as a module (can't `import` it
    directly — `check-db-access` isn't a valid Python identifier)."""
    spec = importlib.util.spec_from_file_location("check_db_access", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_git_env() -> dict[str, str]:
    """A copy of the process environment with every ``GIT_*`` var stripped.

    Found the hard way (while landing it): when this
    test suite itself runs AS a git hook's subprocess (the repo's
    ``pytest`` pre-commit/pre-push hook — see ``.pre-commit-config.yaml``),
    git sets ``GIT_DIR``/``GIT_WORK_TREE``/``GIT_INDEX_FILE`` etc. in the
    hook process's environment for its OWN outer repo, and those vars are
    inherited by any child process unless explicitly cleared. Without this,
    the plain ``git init``/``git commit`` calls below — meant to operate on
    the fresh THROWAWAY ``path`` via ``cwd=``, exactly what this test needs
    to stay isolated from the real checkout — instead follow the inherited
    ``GIT_DIR`` and operate on the OUTER repo instead, silently staging a
    mass "delete everything" against ITS index (the throwaway repo's empty
    tree, committed as if it were the outer repo's). Reproduced by running
    this file's tests through the live pre-commit hook rather than
    directly; passes either way once every subprocess call below is given
    this clean environment instead of inheriting the ambient one.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _init_git_repo(path: Path) -> None:
    env = _clean_git_env()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, env=env)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=path, check=True, env=env
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, env=env)
    (path / "README.md").write_text("placeholder\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, env=env)


def _run_script(cwd: Path) -> subprocess.CompletedProcess:
    # Same reason as _clean_git_env's docstring: the script itself calls
    # `git rev-parse --show-toplevel` (that's the exact behaviour under
    # test), so it is just as vulnerable to an inherited GIT_DIR/
    # GIT_WORK_TREE resolving the wrong repo's toplevel as _init_git_repo's
    # setup commands were.
    return subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--quiet"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_git_env(),
    )


def test_script_exists():
    assert _SCRIPT_PATH.is_file(), f"expected {_SCRIPT_PATH} to exist — did it move?"


def test_scanning_root_follows_invocation_not_script_file(tmp_path):
    """The core regression: two separate throwaway git checkouts, both
    invoking the SAME script file, must each report THEIR OWN toplevel — not
    the tree the script file itself lives in, and not each other's."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    _init_git_repo(repo_a)
    _init_git_repo(repo_b)

    result_a = _run_script(repo_a)
    result_b = _run_script(repo_b)

    expected_a = f"Scanning root: {repo_a.resolve()}"
    expected_b = f"Scanning root: {repo_b.resolve()}"

    assert expected_a in result_a.stdout, result_a.stdout
    assert expected_b in result_b.stdout, result_b.stdout

    # Neither run reports the OTHER checkout's root, nor the tree the script
    # file itself lives in (the pre-fix bug: both would have said that).
    assert expected_b not in result_a.stdout
    assert expected_a not in result_b.stdout
    script_file_tree = f"Scanning root: {_SCRIPT_PATH.resolve().parent.parent}"
    assert script_file_tree not in result_a.stdout
    assert script_file_tree not in result_b.stdout


def test_scanning_root_line_is_always_printed_even_under_quiet(tmp_path):
    """The wrong-tree defect was SILENT — the fix is that the root is always
    visible in the output, `--quiet` included, not just correct internally."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    result = _run_script(repo)
    assert f"Scanning root: {repo.resolve()}" in result.stdout


def test_repo_root_falls_back_to_file_derived_path_when_git_unavailable(monkeypatch):
    """Not a git checkout (or git missing from PATH): falls back to the old
    `__file__`-derived path rather than crashing."""
    module = _load_script_module()

    def _raise(*_args, **_kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(module.subprocess, "run", _raise)
    fallback = module._repo_root()
    assert fallback == _SCRIPT_PATH.resolve().parent.parent


def test_repo_root_falls_back_when_git_rev_parse_fails(monkeypatch):
    """Same fallback when `git` exists but the command itself fails (e.g. run
    somewhere that isn't inside any git checkout)."""
    module = _load_script_module()

    def _raise(*_args, **_kwargs):
        raise subprocess.CalledProcessError(128, ["git", "rev-parse", "--show-toplevel"])

    monkeypatch.setattr(module.subprocess, "run", _raise)
    fallback = module._repo_root()
    assert fallback == _SCRIPT_PATH.resolve().parent.parent


@pytest.mark.parametrize("strict_flag", [[], ["--strict"]])
def test_script_exits_zero_on_a_clean_throwaway_repo(tmp_path, strict_flag):
    """Sanity: an empty git repo has no `backend/` at all, so it's trivially
    clean — exit code must be 0 regardless of --strict."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    # Same _clean_git_env() reason as _init_git_repo/_run_script above —
    # this call site needs it too: without it, an inherited
    # GIT_DIR/GIT_WORK_TREE makes the SCRIPT's own `git rev-parse
    # --show-toplevel` resolve the OUTER repo instead of this throwaway
    # one, so it scans a real (non-empty) tree instead of an empty one —
    # exactly the "certified green against a tree it never touched" defect
    # this whole file exists to catch, just aimed at itself.
    result = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), *strict_flag],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_git_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_offender_is_printed_as_path_line_statement_and_strict_exits_one(tmp_path):
    """A refused commit must show which import broke the rule."""
    repo = tmp_path / "repo"
    (repo / "backend" / "agents").mkdir(parents=True)
    (repo / "backend" / "agents" / "bad.py").write_text(
        "from __future__ import annotations\n\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    )
    (repo / "backend" / "agents" / "ok.py").write_text(
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import sqlalchemy\n"
    )
    _init_git_repo(repo)
    result = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--strict"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_git_env(),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        "backend/agents/bad.py:3: from sqlalchemy.ext.asyncio import AsyncSession" in result.stdout
    )
    assert "ok.py" not in result.stdout
