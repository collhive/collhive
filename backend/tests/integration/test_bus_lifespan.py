"""`BUS_BACKEND` boot-time validation in `backend/main.py`'s lifespan: an unrecognised value refuses
to start with one CRITICAL line,
before the startup database probe - mirrors `test_blob_store_lifespan.py`."""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI

import backend.main as main
from backend.constants import ENV_BUS_BACKEND


@pytest.fixture(autouse=True)
def _fake_hard_exit(monkeypatch):
    def _raise(code):
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", _raise)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["redis", ""])
async def test_invalid_bus_backend_refuses_to_start(monkeypatch, caplog, value):
    monkeypatch.setenv(ENV_BUS_BACKEND, value)

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert ENV_BUS_BACKEND in critical_records[0].getMessage()
