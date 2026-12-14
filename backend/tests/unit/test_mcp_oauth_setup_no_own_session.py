"""Unit guard for backend/services/_mcp_oauth_setup.py.

``write_plan_secret`` runs on the CALLER's session — ``create_mcp_server``,
``update_mcp_server`` and ``rediscover_oauth`` each hold the one their write
commits on — and must never open its own; ``plan_oauth_save`` /
``plan_rediscover`` take no session at all (they run before the write's
session is opened, so no transaction idles during network I/O).

Dedicated single-module guard file, like
``test_manifest_removals_no_own_session.py``. Two legs: BEHAVIOURAL (the
seam explodes if called; the functions still work against a bare fake
``db``) and STRUCTURAL (the shared AST detector), since a direct
``AsyncSessionLocal`` import would bypass the seam entirely.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

import backend
from backend.services._mcp_oauth_setup import (
    OAuthPlan,
    StoredOAuth,
    TypedOAuth,
    plan_oauth_save,
    write_plan_secret,
)
from backend.services._session import override_session_factory
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_mcp_oauth_setup.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    def __call__(self):
        raise AssertionError("_mcp_oauth_setup must never open its own session")


class _FakeDb:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt: object, params: dict | None = None):
        self.statements.append(str(stmt))


@pytest.fixture(autouse=True)
def guard_session_seam():
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


@pytest.mark.asyncio
async def test_manual_plan_and_secret_write_run_on_the_callers_db(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    db = _FakeDb()

    plan = await plan_oauth_save(
        server_id=uuid4(),
        display_name="Manual",
        base_url="https://mcp.example.com",
        public_url=None,
        stored=StoredOAuth(),
        typed=TypedOAuth(
            authorize_url="https://idp.example.com/authorize",
            token_url="https://idp.example.com/token",
            client_id="client",
            client_secret="secret",
        ),
    )
    assert isinstance(plan, OAuthPlan)
    assert plan.discovered_fields == []
    assert db.statements == []

    await write_plan_secret(db, uuid4(), plan)  # type: ignore[arg-type]
    assert len(db.statements) == 1
    assert "pgp_sym_encrypt" in db.statements[0]
    assert plan.secret_value is None


def test_module_never_imports_or_calls_a_session_opening_primitive():
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_mcp_oauth_setup.py has {found} — it must take the "
        "CALLER's db session and never open its own."
    )
