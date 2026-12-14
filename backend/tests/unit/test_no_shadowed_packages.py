"""No top-level module under ``backend/`` shadows a third-party or stdlib one.

CollHive's MCP client package used to be ``backend/mcp``, the same name as the
official ``mcp`` SDK that ``backend/mcp_client/transport.py`` imports since
Any process that started with ``backend/`` first on ``sys.path``
(``python backend/x.py``, ``cd backend && python``, an IDE with cwd=backend)
imported CollHive's package instead of the SDK and failed with
``ImportError: cannot import name 'types' from 'mcp'``. It was renamed to
``backend/mcp_client``; these guards keep any top-level name under
``backend/`` from colliding again.
"""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys
import sysconfig
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BACKEND = REPO / "backend"

# Top-level names an installed distribution ships that are deliberately
# allowed to coincide with one under backend/, each with the reason.
ALLOWED_COLLISIONS = {
    # `caio` (via aiofile) installs a stray top-level `tests` package into
    # site-packages; nothing imports it, and backend/tests is never imported
    # as a top-level `tests` either (pytest uses `backend.tests…`).
    "tests": {"caio"},
}


def _top_level_names() -> set[str]:
    """Every importable top-level name directly under ``backend/``: packages
    (dirs with ``__init__.py``), namespace-style dirs and ``.py`` modules."""
    names: set[str] = set()
    for entry in BACKEND.iterdir():
        if entry.name.startswith((".", "_")):
            continue
        if entry.is_dir() and entry.name.isidentifier():
            names.add(entry.name)
        elif entry.suffix == ".py":
            names.add(entry.stem)
    return names


def test_backend_mcp_does_not_exist():
    """The old name is gone, and no compatibility shim brings it back."""
    assert not (BACKEND / "mcp").exists()
    assert not (BACKEND / "mcp.py").exists()
    assert (BACKEND / "mcp_client" / "transport.py").is_file()


def test_no_top_level_name_under_backend_matches_an_installed_distribution():
    owners = importlib.metadata.packages_distributions()
    collisions = {
        name: sorted(set(owners[name]) - ALLOWED_COLLISIONS.get(name, set()))
        for name in _top_level_names()
        if name in owners
    }
    collisions = {name: dists for name, dists in collisions.items() if dists}
    assert not collisions, (
        "these top-level names under backend/ (mapped to the installed distribution(s) "
        f"shipping the same top-level name) shadow it whenever backend/ is first on "
        f"sys.path: {collisions}. Rename the CollHive package, or, if the colliding "
        "distribution's top-level package is never imported by CollHive, add it to "
        "ALLOWED_COLLISIONS in this file with a one-line reason."
    )


def test_no_top_level_name_under_backend_matches_a_stdlib_module():
    clashes = _top_level_names() & set(sys.stdlib_module_names)
    assert not clashes, f"these names under backend/ shadow the standard library: {clashes}"


def test_mcp_resolves_to_site_packages_with_backend_first_on_sys_path():
    """The real hazard, end to end: with ``backend/`` first on ``sys.path`` the
    SDK (and ``mcp.types``, what the old shadow broke) still imports from
    site-packages."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'backend'); import mcp, mcp.types; print(mcp.__file__)",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    resolved = Path(result.stdout.strip()).resolve()
    site_packages = Path(sysconfig.get_paths()["purelib"]).resolve()
    assert resolved.is_relative_to(site_packages), resolved
    assert not resolved.is_relative_to(BACKEND)
