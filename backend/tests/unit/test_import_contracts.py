"""The `.importlinter` package-boundary contracts actually enforce
something (the third contract
included).

Three contracts, all `type = forbidden`:

- `backend.automations` must not import `backend.api`/`backend.main`/
  `backend.worker`.
- `backend.api` must not import `backend.worker`.
- `backend.storage` must not import `backend.api`/`backend.main`/
  `backend.worker` (the ``BlobStore`` package is a leaf; see
  `backend/storage/__init__.py`'s own module docstring).

Runs the REAL `lint-imports` CLI (`import-linter`) as a subprocess against
the repo's actual `.importlinter` config — not a reimplementation of its
import-graph logic — so this test fails if the tool itself, the config, or
the codebase's actual import shape ever regresses. `npm run lint:imports`
runs the identical command by hand; this is its pytest-visible twin so CI's
`pytest backend/tests` catches a regression too, not only the (JS-toolchain)
pre-commit hook.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _lint_imports_binary() -> Path:
    # `import-linter` ships no `python -m importlinter` entry point (its
    # package `__main__` deliberately isn't runnable — confirmed live:
    # `python -m importlinter` raises "cannot be directly executed") — only
    # the `lint-imports`/`import-linter` console scripts, installed
    # alongside `sys.executable` in the SAME venv/interpreter this test
    # runs under (never assumed to be on the ambient `PATH`, unlike
    # `npm run lint:imports`'s own bare invocation).
    return Path(sys.executable).parent / "lint-imports"


def _run_lint_imports(cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(_lint_imports_binary()), "--config", ".importlinter", "--no-cache"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_contracts_pass_on_the_real_codebase():
    """All the contracts are green against the actual, unmodified codebase
    (the fifth, : only backend.mcp_client.transport imports mcp)."""
    result = _run_lint_imports(_REPO_ROOT)
    assert result.returncode == 0, (
        f"import-linter contracts failed on the real codebase:\n{result.stdout}\n{result.stderr}"
    )
    assert "Contracts: 12 kept, 0 broken." in result.stdout


def _build_shadow_repo(tmp_path: Path) -> Path:
    """A `backend` package tree, rooted at *tmp_path*, that `lint-imports`
    can analyze as if it WERE the real repo — WITHOUT ever writing into
    the real one (the first cut created
    `backend/automations/_scratch_import_violation.py` inside the actual
    source tree, removed only in a `finally` — a hard interrupt (or
    landing mid-`pre-push`) left it behind for real).

    Every top-level entry of the real `backend/` package is SYMLINKED
    into the shadow tree unchanged, except `automations/` itself, which
    is rebuilt as a REAL directory of symlinks to its own real contents
    PLUS one new, real, throwaway module — the only actual file this
    function ever creates, and it lives entirely under *tmp_path*.
    `lint-imports` resolves `backend` from its OWN process's working
    directory (confirmed empirically — see the module docstring below for
    how this was verified before trusting it), so running it with
    `cwd=<shadow repo>` analyzes this constructed tree, not the real one.
    """
    real_backend = _REPO_ROOT / "backend"
    shadow_backend = tmp_path / "backend"
    shadow_automations = shadow_backend / "automations"
    shadow_automations.mkdir(parents=True)

    for entry in real_backend.iterdir():
        if entry.name in ("__pycache__", "automations"):
            continue
        (shadow_backend / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    real_automations = real_backend / "automations"
    for entry in real_automations.iterdir():
        if entry.name == "__pycache__":
            continue
        (shadow_automations / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    (shadow_automations / "_scratch_violation.py").write_text(
        "import backend.main  # noqa: F401 - deliberate contract violation, see test\n"
    )

    (tmp_path / ".importlinter").write_text((_REPO_ROOT / ".importlinter").read_text())
    return tmp_path


def test_import_contracts_catch_a_deliberate_violation(tmp_path):
    """A module under `backend.automations` importing `backend.main` makes
    the FIRST contract fail — the mutation proof for this gate. Built
    entirely under `tmp_path` — see
    `_build_shadow_repo`'s own docstring for the symlink-farm mechanism
    and why it's safe to trust: verified directly (during this test's own
    authoring) that a plain `os.listdir()` on the REAL repo's
    `backend/automations/` shows no trace of `_scratch_violation.py`
    before, during, or after this test runs.
    """
    shadow_repo = _build_shadow_repo(tmp_path)
    real_automations_before = set(os.listdir(_REPO_ROOT / "backend" / "automations"))

    result = _run_lint_imports(shadow_repo)

    real_automations_after = set(os.listdir(_REPO_ROOT / "backend" / "automations"))
    assert real_automations_before == real_automations_after, (
        "the real backend/automations/ directory must never be written to by this test"
    )

    assert result.returncode != 0, (
        f"expected the deliberate backend.automations -> backend.main import to fail "
        f"the contract, but lint-imports exited 0:\n{result.stdout}"
    )
    assert "backend.automations must not import the web tier" in result.stdout
    assert "BROKEN" in result.stdout


def test_shadow_repo_itself_is_clean_without_the_violation(tmp_path):
    """Sanity check on the shadow-repo mechanism itself (not just the
    violation case): the SAME symlink farm, with no extra file added,
    must reproduce the real repo's own green result — proving a failure
    in the test above would be about the violation, not an artifact of
    analyzing a symlinked tree instead of the real one.
    """
    shadow_backend = tmp_path / "backend"
    shadow_automations = shadow_backend / "automations"
    shadow_automations.mkdir(parents=True)
    real_backend = _REPO_ROOT / "backend"
    for entry in real_backend.iterdir():
        if entry.name in ("__pycache__", "automations"):
            continue
        (shadow_backend / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    for entry in (real_backend / "automations").iterdir():
        if entry.name == "__pycache__":
            continue
        (shadow_automations / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    (tmp_path / ".importlinter").write_text((_REPO_ROOT / ".importlinter").read_text())

    result = _run_lint_imports(tmp_path)
    assert result.returncode == 0, result.stdout
    assert "Contracts: 12 kept, 0 broken." in result.stdout


def _build_storage_shadow_repo(tmp_path: Path) -> Path:
    """Same shadow-repo mechanism as `_build_shadow_repo`, but rebuilds
    `backend/storage/` (not `backend/automations/`) as the real directory
    that gets one extra, throwaway violating module — the mutation proof
    for the THIRD contract (`backend.storage` must
    stay a leaf).
    """
    real_backend = _REPO_ROOT / "backend"
    shadow_backend = tmp_path / "backend"
    shadow_storage = shadow_backend / "storage"
    shadow_storage.mkdir(parents=True)

    for entry in real_backend.iterdir():
        if entry.name in ("__pycache__", "storage"):
            continue
        (shadow_backend / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    real_storage = real_backend / "storage"
    for entry in real_storage.iterdir():
        if entry.name == "__pycache__":
            continue
        (shadow_storage / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    (shadow_storage / "_scratch_violation.py").write_text(
        "import backend.main  # noqa: F401 - deliberate contract violation, see test\n"
    )

    (tmp_path / ".importlinter").write_text((_REPO_ROOT / ".importlinter").read_text())
    return tmp_path


def test_storage_leaf_contract_catches_a_deliberate_violation(tmp_path):
    """A module under `backend.storage` importing `backend.main` makes the
    THIRD contract fail — the mutation proof for this gate, mirroring
    `test_import_contracts_catch_a_deliberate_violation` above exactly, one
    package over.
    """
    shadow_repo = _build_storage_shadow_repo(tmp_path)
    real_storage_before = set(os.listdir(_REPO_ROOT / "backend" / "storage"))

    result = _run_lint_imports(shadow_repo)

    real_storage_after = set(os.listdir(_REPO_ROOT / "backend" / "storage"))
    assert real_storage_before == real_storage_after, (
        "the real backend/storage/ directory must never be written to by this test"
    )

    assert result.returncode != 0, (
        f"expected the deliberate backend.storage -> backend.main import to fail "
        f"the contract, but lint-imports exited 0:\n{result.stdout}"
    )
    assert "backend.storage must not import the web tier" in result.stdout
    assert "BROKEN" in result.stdout
