"""The running version: parsing of the three build-time env vars
into ``VersionInfo``. Bad or missing values are unknown, never a boot refusal."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from backend.services import release_info
from backend.tests.fixtures.caplog_records import own_records

VARS = ("RELEASE_VERSION", "RELEASE_COMMIT", "RELEASE_BUILT_AT", "ENVIRONMENT")
SHA = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for v in VARS:
        monkeypatch.delenv(v, raising=False)
    release_info.get_version_info.cache_clear()
    yield
    release_info.get_version_info.cache_clear()


def test_a_full_release_parses(monkeypatch):
    monkeypatch.setenv("RELEASE_VERSION", "0.0.1")
    monkeypatch.setenv("RELEASE_COMMIT", SHA)
    monkeypatch.setenv("RELEASE_BUILT_AT", "2026-11-02T09:30:00Z")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    info = release_info.load_version_info()
    assert info.version == "0.0.1"
    assert info.commit == SHA
    assert info.built_at == datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
    assert info.environment == "staging"


def test_unset_is_unknown_without_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        info = release_info.load_version_info()
    assert (info.version, info.commit, info.built_at) == (None, None, None)
    assert own_records(caplog, "backend") == []


def test_empty_and_whitespace_mean_unset(monkeypatch, caplog):
    monkeypatch.setenv("RELEASE_VERSION", "")
    monkeypatch.setenv("RELEASE_COMMIT", "   ")
    monkeypatch.setenv("RELEASE_BUILT_AT", "")
    with caplog.at_level(logging.WARNING):
        info = release_info.load_version_info()
    assert (info.version, info.commit, info.built_at) == (None, None, None)
    assert own_records(caplog, "backend") == []


@pytest.mark.parametrize(
    ("var", "bad"),
    [
        ("RELEASE_VERSION", "v0.0.1"),
        ("RELEASE_VERSION", "0.0"),
        ("RELEASE_VERSION", "1.2.3-rc1"),
        ("RELEASE_VERSION", "latest"),
        ("RELEASE_VERSION", "١.٢.٣"),
        ("RELEASE_COMMIT", "abc12"),
        ("RELEASE_COMMIT", "zzzzzzzz"),
        ("RELEASE_COMMIT", "a" * 41),
        ("RELEASE_BUILT_AT", "yesterday"),
        ("RELEASE_BUILT_AT", "2026-13-45T99:00:00Z"),
    ],
)
def test_an_invalid_value_is_unknown_with_one_warning_naming_the_variable(
    monkeypatch, caplog, var, bad
):
    monkeypatch.setenv(var, bad)
    with caplog.at_level(logging.WARNING):
        info = release_info.load_version_info()
    field = {"RELEASE_VERSION": "version", "RELEASE_COMMIT": "commit"}.get(var, "built_at")
    assert getattr(info, field) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and var in warnings[0].getMessage()


def test_one_bad_variable_does_not_discard_the_good_ones(monkeypatch):
    monkeypatch.setenv("RELEASE_VERSION", "0.0.1")
    monkeypatch.setenv("RELEASE_COMMIT", "nope")
    info = release_info.load_version_info()
    assert info.version == "0.0.1" and info.commit is None


def test_a_naive_build_time_is_taken_as_utc(monkeypatch):
    monkeypatch.setenv("RELEASE_BUILT_AT", "2026-11-04T10:00:00")
    assert release_info.load_version_info().built_at == datetime(2026, 11, 4, 10, tzinfo=UTC)


def test_the_environment_defaults_to_development(monkeypatch):
    assert release_info.load_version_info().environment == "development"
    monkeypatch.setenv("ENVIRONMENT", "")
    assert release_info.load_version_info().environment == "development"
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert release_info.load_version_info().environment == "production"


def test_get_version_info_is_parsed_once(monkeypatch):
    monkeypatch.setenv("RELEASE_VERSION", "0.0.1")
    first = release_info.get_version_info()
    monkeypatch.setenv("RELEASE_VERSION", "9.9.9")
    assert release_info.get_version_info() is first
