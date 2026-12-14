"""``BUS_BACKEND``: a closed set validated at
startup like ``BLOB_STORE``. Pure parsing - no I/O."""

from __future__ import annotations

import pytest

from backend.bus import BusBackend, BusConfigError, resolve_bus_backend
from backend.constants import DEFAULT_BUS_BACKEND, ENV_BUS_BACKEND


def test_unset_defaults_to_postgres(monkeypatch):
    monkeypatch.delenv(ENV_BUS_BACKEND, raising=False)
    assert resolve_bus_backend() is BusBackend.POSTGRES
    assert DEFAULT_BUS_BACKEND == "postgres"


@pytest.mark.parametrize("raw", ["postgres", "POSTGRES", "  Postgres  "])
def test_postgres_is_accepted_case_and_whitespace_insensitively(raw):
    assert resolve_bus_backend(raw) is BusBackend.POSTGRES


def test_the_environment_is_read_when_no_value_is_passed(monkeypatch):
    monkeypatch.setenv(ENV_BUS_BACKEND, "postgres")
    assert resolve_bus_backend() is BusBackend.POSTGRES
    monkeypatch.setenv(ENV_BUS_BACKEND, "redis")
    with pytest.raises(BusConfigError):
        resolve_bus_backend()


@pytest.mark.parametrize("raw", ["redis", "memory", "nats", "", "   "])
def test_anything_else_is_refused_naming_the_variable_and_every_valid_value(raw):
    # 'memory' is the in-process fallback of a process that never started the
    # bus - not a deployment choice - and an explicit empty value is rejected
    # rather than silently defaulted (a closed-set enum, like BLOB_STORE).
    with pytest.raises(BusConfigError) as excinfo:
        resolve_bus_backend(raw)
    message = str(excinfo.value)
    assert ENV_BUS_BACKEND in message
    assert "postgres" in message


# --- the in-process fallback is for development and tests only ------------------


@pytest.mark.parametrize("environment", ["production", "prod", "staging"])
def test_a_process_with_no_bus_refuses_the_silent_fallback_outside_dev_and_test(
    monkeypatch, environment
):
    from backend.bus import BusError, get_bus, set_bus

    set_bus(None)
    monkeypatch.setenv("ENVIRONMENT", environment)
    with pytest.raises(BusError, match="start_bus"):
        get_bus()


@pytest.mark.parametrize("environment", ["", "dev", "development", "test"])
def test_dev_and_test_fall_back_to_the_in_process_bus(monkeypatch, environment):
    from backend.bus import get_bus, set_bus
    from backend.bus.memory import MemoryBus

    set_bus(None)
    monkeypatch.setenv("ENVIRONMENT", environment)
    try:
        assert isinstance(get_bus(), MemoryBus)
    finally:
        set_bus(None)


def test_an_installed_bus_is_used_whatever_the_environment(monkeypatch):
    from backend.bus import get_bus, set_bus
    from backend.bus.memory import MemoryBus

    bus = MemoryBus()
    monkeypatch.setenv("ENVIRONMENT", "production")
    set_bus(bus)
    try:
        assert get_bus() is bus
    finally:
        set_bus(None)
