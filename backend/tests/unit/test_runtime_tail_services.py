"""Unit tests for the runtime-tail service helpers.

Covers the three new Shape-A modules extracted from the chat/dispatch hot
path (``backend/providers/registry.py``, ``backend/llm_discovery/discoverer.py``,
``backend/api_wrappers/runtime.py``): ``_provider_registry.py``,
``_llm_discovery.py``, and ``_api_wrappers_runtime.py``.

Two concerns, mirroring the sibling dispatch-path guard
(``backend/tests/unit/test_dispatch_path_no_own_session.py``):

1. Structural guard — these modules must never open their own session; they
   take the CALLER's already-open ``db`` (see each module's docstring for
   why: the chat-dispatch hot path cannot afford a second connection per
   turn/call). Uses the shared AST detector in
   ``backend/tests/fixtures/no_own_session.py`` — self-tests for the
   detector itself live once, in ``test_no_own_session_detector.py``.
2. Behavioural — each helper is a thin, literal wrapper around one query.
   These are exercised here with a fake ``AsyncSession`` (never a real
   database — that's what backend/tests/unit/ means) asserting the helper
   calls ``db.execute`` exactly once and returns exactly what the query
   result gives back, unchanged.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import backend
from backend.services import _api_wrappers_runtime, _llm_discovery, _provider_registry
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_SERVICES_DIR = REPO / "backend" / "services"

GUARDED_MODULE_NAMES = (
    "_provider_registry.py",
    "_llm_discovery.py",
    "_api_wrappers_runtime.py",
)

_MODULES = [_SERVICES_DIR / name for name in GUARDED_MODULE_NAMES]


def test_all_guarded_modules_exist():
    missing = [p for p in _MODULES if not p.is_file()]
    assert not missing, (
        f"expected these runtime-tail helper modules to exist: {missing} — "
        f"did one get renamed/moved without updating this guard's list?"
    )


@pytest.mark.parametrize("path", _MODULES, ids=lambda p: p.name)
def test_runtime_tail_module_never_opens_its_own_session(path: Path):
    found = session_opening_violations(path)
    assert not found, (
        f"{path.relative_to(REPO)} has {found} — this runtime-tail helper must "
        f"take the CALLER's db session and NEVER open its own (a second "
        f"connection here would add one per chat turn/tool call on the hot "
        f"path — see this module's docstring)."
    )


# ---------------------------------------------------------------------------
# Behavioural — fake AsyncSession, never a real database
# ---------------------------------------------------------------------------


class _FakeExecuteResult:
    """Stands in for the object ``db.execute(...)`` returns."""

    def __init__(self, *, one_or_none=None, scalar_one_or_none=None, rows=None):
        self._one_or_none = one_or_none
        self._scalar_one_or_none = scalar_one_or_none
        self._rows = rows if rows is not None else []

    def one_or_none(self):
        return self._one_or_none

    def scalar_one_or_none(self):
        return self._scalar_one_or_none

    def __iter__(self):
        return iter(self._rows)


def _fake_db(result: _FakeExecuteResult) -> MagicMock:
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


# -- _provider_registry.py ---------------------------------------------------


@pytest.mark.asyncio
async def test_get_model_and_provider_enabled_returns_the_row_unchanged():
    row = (True, False)
    db = _fake_db(_FakeExecuteResult(one_or_none=row))
    result = await _provider_registry.get_model_and_provider_enabled(db, uuid4())
    assert result is row
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_model_and_provider_enabled_passes_through_none():
    db = _fake_db(_FakeExecuteResult(one_or_none=None))
    result = await _provider_registry.get_model_and_provider_enabled(db, uuid4())
    assert result is None


@pytest.mark.asyncio
async def test_get_model_provider_credential_row_returns_the_row_unchanged():
    row = MagicMock(model_identifier="gpt-x", api_key="sk-plain")
    db = _fake_db(_FakeExecuteResult(one_or_none=row))
    result = await _provider_registry.get_model_provider_credential_row(db, uuid4())
    assert result is row
    db.execute.assert_awaited_once()


# -- _llm_discovery.py --------------------------------------------------------


@pytest.mark.asyncio
async def test_get_decrypted_credential_returns_the_row_unchanged():
    row = MagicMock(api_key="sk-plain")
    db = _fake_db(_FakeExecuteResult(one_or_none=row))
    result = await _llm_discovery.get_decrypted_credential(db, uuid4())
    assert result is row
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_decrypted_credential_passes_through_none():
    db = _fake_db(_FakeExecuteResult(one_or_none=None))
    result = await _llm_discovery.get_decrypted_credential(db, uuid4())
    assert result is None


@pytest.mark.asyncio
async def test_existing_model_identifiers_builds_a_set_from_rows():
    db = _fake_db(_FakeExecuteResult(rows=[("model-a",), ("model-b",), ("model-a",)]))
    result = await _llm_discovery.existing_model_identifiers(db, uuid4())
    assert result == {"model-a", "model-b"}
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_existing_model_identifiers_empty_when_no_rows():
    db = _fake_db(_FakeExecuteResult(rows=[]))
    result = await _llm_discovery.existing_model_identifiers(db, uuid4())
    assert result == set()


# -- _api_wrappers_runtime.py --------------------------------------------------


@pytest.mark.asyncio
async def test_get_wrapper_for_mcp_server_returns_the_wrapper_unchanged():
    wrapper = MagicMock()
    db = _fake_db(_FakeExecuteResult(scalar_one_or_none=wrapper))
    result = await _api_wrappers_runtime.get_wrapper_for_mcp_server(db, uuid4())
    assert result is wrapper
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_wrapper_for_mcp_server_passes_through_none():
    db = _fake_db(_FakeExecuteResult(scalar_one_or_none=None))
    result = await _api_wrappers_runtime.get_wrapper_for_mcp_server(db, uuid4())
    assert result is None
