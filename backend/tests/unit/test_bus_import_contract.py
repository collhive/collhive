"""Contract 12 bites: only
``backend.bus.postgres`` imports ``asyncpg``. Same shadow-repo mechanism as the
other contracts' tests (a symlink farm of the real ``backend/`` under
``tmp_path`` with one planted module; the real tree is never written to)."""

from __future__ import annotations

import pytest

from backend.tests.unit.test_import_contracts import _run_lint_imports
from backend.tests.unit.test_sandbox_runner_import_contract import _shadow_repo_with

BUS_ASYNCPG_ONLY = "only backend.bus.postgres imports asyncpg"


def _broken(stdout: str) -> bool:
    return any(
        line.startswith(BUS_ASYNCPG_ONLY) and " BROKEN" in line for line in stdout.splitlines()
    )


@pytest.mark.parametrize(
    ("package", "violation"),
    [
        ("turns", "import asyncpg\n"),
        ("services", "from asyncpg import Connection\n"),
        ("api", "import asyncpg.exceptions\n"),
        # The other module of the bus package is no exception either.
        ("bus", "import asyncpg\n"),
    ],
)
def test_asyncpg_outside_the_postgres_backend_breaks_contract_12(tmp_path, package, violation):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, package, violation))
    assert result.returncode != 0, result.stdout
    assert _broken(result.stdout), result.stdout


def test_the_real_postgres_backend_is_the_one_allowed_importer(tmp_path):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, "turns", "import json\n"))
    assert result.returncode == 0, result.stdout
    assert any(
        line.startswith(BUS_ASYNCPG_ONLY) and " KEPT" in line for line in result.stdout.splitlines()
    )
