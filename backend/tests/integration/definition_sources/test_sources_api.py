"""Definition sources: CRUD, the write-only token, refresh and the cached catalogue.
The database, the services and the guarded fetcher are real; only the
network (resolver and transport) is replaced."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from backend.constants import DEFINITION_SOURCE_CATALOG_STALE_SECONDS
from backend.db.constants import AdminActionType
from backend.db.models.services import DefinitionSource
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions_source import BASE_URL, TOKEN, SourceFixture
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio


async def _create(client, name="Acme mirror", url=BASE_URL, **extra):
    return await client.post(SOURCES, json={"display_name": name, "base_url": url, **extra})


async def test_every_route_is_admin_only(db):
    user = await make_user(db)
    sid = uuid.uuid4()
    pick = {"source_id": str(sid), "kind": "service", "definition_id": "x", "version": "1.0.0"}
    async with client_for(make_app(user, admin=False)) as client:
        calls = [
            client.get(SOURCES),
            client.post(SOURCES, json={"display_name": "a", "base_url": BASE_URL}),
            client.patch(f"{SOURCES}/{sid}", json={"enabled": False}),
            client.delete(f"{SOURCES}/{sid}"),
            client.put(f"{SOURCES}/{sid}/token", json={"token": "t"}),
            client.delete(f"{SOURCES}/{sid}/token"),
            client.post(f"{SOURCES}/{sid}/refresh"),
            client.get(f"{DEFS}/catalog"),
            client.post(f"{DEFS}/catalog/preview", json=pick),
            client.post(f"{DEFS}/catalog/use", json=pick),
        ]
        for call in calls:
            assert (await call).status_code == 403


async def test_create_list_and_the_response_never_carries_the_token(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        created = await _create(client, url=BASE_URL + "/")
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["display_name"] == "Acme mirror"
        assert body["base_url"] == BASE_URL  # trailing slash normalised away
        assert body["enabled"] is True and body["has_token"] is False
        assert body["fetched_at"] is None and body["definition_count"] is None
        assert "token" not in body
        listed = (await client.get(SOURCES)).json()
    assert [s["id"] for s in listed] == [body["id"]]
    (event,) = audit.of(AdminActionType.DEFINITION_SOURCE_CREATED)
    assert event.source_id == body["id"] and event.base_url == BASE_URL


async def test_the_audited_url_has_no_userinfo_or_query(db, admin, audit, monkeypatch):
    """A URL with userinfo or a query is refused on the way in; a stored one (older rows)
    would still be audited without them."""
    from backend.services.definition_sources import audit_url

    assert audit_url("https://u:pw@h.example/p?token=abc#frag") == "https://h.example/p"
    async with client_for(make_app(admin)) as client:
        for bad in ("https://u:pw@h.example/p", "https://h.example/p?token=abc"):
            refused = await _create(client, url=bad)
            assert refused.status_code == 422
            assert refused.json()["detail"]["code"] == "url_invalid"
            assert "pw" not in refused.text and "abc" not in refused.text
    assert audit.of(AdminActionType.DEFINITION_SOURCE_CREATED) == []


async def test_refusals_are_422_with_code_field_message_and_a_taken_name_is_409(
    db, admin, monkeypatch
):
    async with client_for(make_app(admin)) as client:
        assert (await _create(client)).status_code == 201
        taken = await _create(client, name="ACME MIRROR", url=BASE_URL + "/other")
        assert taken.status_code == 409
        assert taken.json()["detail"]["code"] == "display_name_taken"

        blank = await _create(client, name="   ")
        assert blank.status_code == 422
        assert blank.json()["detail"] == {
            "code": "name_required",
            "field": "display_name",
            "message": blank.json()["detail"]["message"],
        }
        long_name = await _create(client, name="x" * 101)
        assert long_name.json()["detail"]["code"] == "name_too_long"
        assert (await _create(client, name="B", url="ftp://x.example")).status_code == 422
        assert (await _create(client, name="B", url="")).json()["detail"]["field"] == "base_url"

        monkeypatch.setenv("ENVIRONMENT", "production")
        http = await _create(client, name="Plain", url="http://mirror.lan/d")
        assert http.status_code == 422 and http.json()["detail"]["code"] == "url_scheme"
        monkeypatch.setenv("ENVIRONMENT", "development")
        assert (await _create(client, name="Plain", url="http://mirror.lan/d")).status_code == 201

        extra = await client.post(SOURCES, json={"display_name": "q", "base_url": BASE_URL, "x": 1})
        assert extra.status_code == 422


async def test_token_is_write_only_encrypted_and_never_audited_or_logged(
    db, admin, audit, caplog, source_fixture
):
    caplog.set_level(logging.DEBUG)
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        put = await client.put(f"{SOURCES}/{sid}/token", json={"token": TOKEN})
        assert put.status_code == 200, put.text
        assert put.json()["has_token"] is True
        assert TOKEN not in put.text
        assert TOKEN not in (await client.get(SOURCES)).text

        stored = (
            await db.execute(select(DefinitionSource.token).where(DefinitionSource.id == sid))
        ).scalar_one()
        assert isinstance(stored, bytes) and TOKEN.encode() not in stored  # pgcrypto ciphertext

        for value in ("", "   "):
            refused = await client.put(f"{SOURCES}/{sid}/token", json={"token": value})
            assert refused.status_code == 422
            assert refused.json()["detail"]["code"] == "token_required"
        too_big = await client.put(f"{SOURCES}/{sid}/token", json={"token": "x" * 5000})
        assert too_big.status_code == 422
        bad = await client.put(f"{SOURCES}/{sid}/token", json={"token": "a\nb"})
        assert bad.json()["detail"]["code"] == "token_invalid"

        cleared = await client.delete(f"{SOURCES}/{sid}/token")
        assert cleared.status_code == 200 and cleared.json()["has_token"] is False
        assert (await client.delete(f"{SOURCES}/{sid}/token")).status_code == 200  # idempotent

    (set_event,) = audit.of(AdminActionType.DEFINITION_SOURCE_TOKEN_SET)
    assert set_event.source_id == sid
    assert len(audit.of(AdminActionType.DEFINITION_SOURCE_TOKEN_CLEARED)) >= 1
    assert TOKEN not in audit.text()
    assert all(TOKEN not in r.getMessage() and TOKEN not in str(r.args) for r in caplog.records)


async def test_a_422_on_the_token_route_does_not_log_the_body(db, admin, caplog, monkeypatch):
    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    caplog.set_level(logging.DEBUG)
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        await client.put(f"{SOURCES}/{sid}/token", json={"token": TOKEN + "x" * 5000})
    assert all(TOKEN not in r.getMessage() for r in caplog.records)
    assert all(TOKEN not in str(getattr(r, "request_body", "")) for r in caplog.records)


async def test_changing_the_origin_clears_the_token_and_the_cache(db, admin, audit, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        await client.put(f"{SOURCES}/{sid}/token", json={"token": TOKEN})
        source_fixture.required_token = TOKEN
        assert (await client.post(f"{SOURCES}/{sid}/refresh")).status_code == 200

        # Same origin, other path: the token stays, and so does nothing else of note.
        same = await client.patch(f"{SOURCES}/{sid}", json={"base_url": BASE_URL + "/v2"})
        assert same.json()["has_token"] is True

        moved = await client.patch(f"{SOURCES}/{sid}", json={"base_url": "https://other.example/p"})
        assert moved.status_code == 200
        assert moved.json()["has_token"] is False
        assert moved.json()["fetched_at"] is None and moved.json()["definition_count"] is None

        renamed = await client.patch(f"{SOURCES}/{sid}", json={"display_name": "Renamed"})
        assert renamed.json()["display_name"] == "Renamed"
        off = await client.patch(f"{SOURCES}/{sid}", json={"enabled": False})
        assert off.json()["enabled"] is False
        empty = await client.patch(f"{SOURCES}/{sid}", json={})
        assert empty.status_code == 200
        assert (
            await client.patch(f"{SOURCES}/{uuid.uuid4()}", json={"enabled": True})
        ).status_code == 404
    updates = audit.of(AdminActionType.DEFINITION_SOURCE_UPDATED)
    assert any(getattr(u, "token_cleared", False) for u in updates)
    assert TOKEN not in audit.text()


async def test_delete_audits_and_removes(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        assert (await client.delete(f"{SOURCES}/{sid}")).status_code == 204
        assert (await client.delete(f"{SOURCES}/{sid}")).status_code == 404
        assert (await client.get(SOURCES)).json() == []
    (event,) = audit.of(AdminActionType.DEFINITION_SOURCE_DELETED)
    assert event.source_id == sid


async def test_refresh_fetches_with_the_token_to_the_sources_origin_and_caches(
    db, admin, source_fixture, caplog
):
    caplog.set_level(logging.DEBUG)
    source_fixture.required_token = TOKEN
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        no_token = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
        assert no_token["fetch_error"] and no_token["fetched_at"] is None
        assert TOKEN not in no_token["fetch_error"]

        await client.put(f"{SOURCES}/{sid}/token", json={"token": TOKEN})
        ok = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
    assert ok["fetch_error"] is None and ok["fetched_at"] is not None
    assert ok["definition_count"] == 4
    sent = [r for r in source_fixture.requests if r.url.path.endswith("index.json")]
    assert sent[-1].headers["authorization"] == f"Bearer {TOKEN}"
    assert {r.headers["host"] for r in source_fixture.requests} == {"defs.example.test"}
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


async def test_a_failed_refresh_keeps_the_old_catalogue_and_says_why(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        first = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
        assert first["definition_count"] == 4

        source_fixture.index_override = b'{"index_schema": 2, "definitions": []}'
        failed = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
        assert "format version" in failed["fetch_error"]
        assert failed["definition_count"] == 4  # the previous catalogue is kept
        assert failed["fetched_at"] == first["fetched_at"]

        source_fixture.index_override = b"not json"
        assert "valid JSON" in (await client.post(f"{SOURCES}/{sid}/refresh")).json()["fetch_error"]
        source_fixture.index_override = None
        again = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
        assert again["fetch_error"] is None


async def test_an_oversize_index_is_cut_off_while_streaming(db, admin, source_fixture):
    source_fixture.index_override = b"x" * (600 * 1024)
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        out = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
    assert "larger than" in out["fetch_error"] and out["fetched_at"] is None


async def test_a_blocked_address_is_a_fetch_error_not_a_crash(
    db, admin, source_fixture, monkeypatch
):
    source_fixture.install(monkeypatch, address="169.254.169.254")
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        out = (await client.post(f"{SOURCES}/{sid}/refresh")).json()
    assert "does not connect" in out["fetch_error"]
    assert source_fixture.requests == []


async def test_the_catalogue_lists_enabled_sources_filtered_by_kind_and_hides_incompatible(
    db, admin, source_fixture
):
    from backend.tests.fixtures.definitions import fixture_files
    from backend.tests.fixtures.definitions_source import bump

    smb = fixture_files("smb_share_py")
    source_fixture.add_version(
        bump(smb, "2.0.0", _code="# v2\n"), requires={"definition_schema": 1, "context_api": 99}
    )
    source_fixture.add_version(bump(smb, "1.2.0", _code="# v1.2\n"))
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        out = (await client.get(f"{DEFS}/catalog")).json()
        assert [s["id"] for s in out["sources"]] == [sid]
        entries = {(e["kind"], e["id"]): e for e in out["entries"]}
        assert len(entries) == 4
        smb_entry = entries[("service", "smb-share")]
        assert smb_entry["latest_version"] == "1.2.0"
        assert smb_entry["versions"] == ["1.2.0", "1.0.0"]
        assert smb_entry["unavailable_versions"] == [
            {"version": "2.0.0", "reason": "context_api_unsupported"}
        ]
        assert out["unavailable_count"] == 1
        assert smb_entry["source_name"] == "Acme mirror" and smb_entry["imported_as"] == []

        only = (await client.get(f"{DEFS}/catalog", params={"kind": "workspace"})).json()
        assert [e["id"] for e in only["entries"]] == ["text-tools"]

        await client.patch(f"{SOURCES}/{sid}", json={"enabled": False})
        gone = (await client.get(f"{DEFS}/catalog")).json()
        assert gone["entries"] == [] and gone["sources"] == []


async def test_a_version_needing_a_newer_definition_schema_is_hidden_too(db, admin, source_fixture):
    from backend.constants import DEFINITION_SCHEMA_VERSIONS
    from backend.tests.fixtures.definitions import fixture_files
    from backend.tests.fixtures.definitions_source import bump

    too_new = max(DEFINITION_SCHEMA_VERSIONS) + 1
    source_fixture.add_version(
        bump(fixture_files("text_tools"), "4.0.0"), requires={"definition_schema": too_new}
    )
    async with client_for(make_app(admin)) as client:
        await _create(client)
        out = (await client.get(f"{DEFS}/catalog", params={"kind": "workspace"})).json()
    (entry,) = out["entries"]
    assert entry["latest_version"] == "1.0.0"
    assert entry["unavailable_versions"] == [
        {"version": "4.0.0", "reason": "definition_schema_unsupported"}
    ]


async def test_staleness_fetches_after_fifteen_minutes_and_only_when_asked(
    db, admin, source_fixture
):
    assert DEFINITION_SOURCE_CATALOG_STALE_SECONDS == 15 * 60
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        # Creating a source and listing sources fetch nothing: nothing runs in the background.
        assert (await client.get(SOURCES)).status_code == 200
        assert source_fixture.requests == []

        await client.get(f"{DEFS}/catalog")  # never fetched: fetch
        assert len(source_fixture.requests) == 1
        await client.get(f"{DEFS}/catalog")  # fresh: served from the cache
        await client.get(f"{DEFS}/catalog", params={"kind": "service"})
        assert len(source_fixture.requests) == 1

        row = (
            await db.execute(select(DefinitionSource).where(DefinitionSource.id == sid))
        ).scalar_one()
        row.fetched_at = datetime.now(UTC) - timedelta(minutes=14)
        await db.flush()
        await client.get(f"{DEFS}/catalog")
        assert len(source_fixture.requests) == 1  # 14 minutes: still fresh

        row.fetched_at = datetime.now(UTC) - timedelta(minutes=16)
        await db.flush()
        await client.get(f"{DEFS}/catalog")
        assert len(source_fixture.requests) == 2  # stale: refreshed

        await client.get(f"{DEFS}/catalog", params={"refresh": "true"})
        assert len(source_fixture.requests) == 3  # an explicit Refresh always fetches


async def test_a_source_that_fails_does_not_hide_the_others(db, admin, source_fixture, monkeypatch):
    other = SourceFixture.standard("https://other.example.test/d")
    original = source_fixture.__call__

    def route(request):
        if request.url.host == "10.20.30.40" and request.headers["host"] == "other.example.test":
            return other(request)
        return original(request)

    import httpx

    from backend.definitions import fetch

    monkeypatch.setattr(fetch, "_transport_factory", lambda: httpx.MockTransport(route))
    other.index_override = b"{"
    async with client_for(make_app(admin)) as client:
        good = (await _create(client, name="Good")).json()["id"]
        bad = (await _create(client, name="Bad", url="https://other.example.test/d")).json()["id"]
        out = (await client.get(f"{DEFS}/catalog")).json()
    statuses = {s["id"]: s for s in out["sources"]}
    assert statuses[good]["fetch_error"] is None
    assert "valid JSON" in statuses[bad]["fetch_error"]
    assert {e["source_id"] for e in out["entries"]} == {good}


async def test_a_pre_fetch_url_check_refuses_nothing_more_than_the_fetcher_does(db, admin):
    """The source row stores only a normalised base URL: nothing to fetch with a stray query."""
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
    row = (
        await db.execute(text("SELECT base_url FROM definition_sources WHERE id = :i"), {"i": sid})
    ).scalar_one()
    assert row == BASE_URL


async def test_a_malformed_redirect_is_a_fetch_error_not_a_500(db, admin, source_fixture):
    source_fixture.overrides["/pub/index.json"] = httpx.Response(
        302, headers={"location": "https://defs.example.test:99999/x"}
    )
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]
        out = await client.post(f"{SOURCES}/{sid}/refresh")
        assert out.status_code == 200, out.text
        assert out.json()["fetch_error"] and out.json()["fetched_at"] is None
        catalog = await client.get(f"{DEFS}/catalog")
        assert catalog.status_code == 200


async def test_an_unexpected_error_in_one_source_does_not_hide_the_others(
    db, admin, source_fixture, monkeypatch, caplog
):
    from backend.definitions import fetch

    real = fetch.fetch_bytes

    async def flaky(base_url, token, relative, max_bytes):
        if "bad.example.test" in base_url:
            raise RuntimeError(f"boom with {TOKEN} inside")
        return await real(base_url, token, relative, max_bytes)

    monkeypatch.setattr(fetch, "fetch_bytes", flaky)
    caplog.set_level(logging.WARNING)
    async with client_for(make_app(admin)) as client:
        good = (await _create(client, name="Good")).json()["id"]
        bad = (await _create(client, name="Bad", url="https://bad.example.test/d")).json()["id"]
        await client.put(f"{SOURCES}/{bad}/token", json={"token": TOKEN})
        out = await client.get(f"{DEFS}/catalog")
    assert out.status_code == 200, out.text
    statuses = {s["id"]: s for s in out.json()["sources"]}
    assert statuses[good]["fetch_error"] is None
    assert statuses[bad]["fetch_error"] and TOKEN not in statuses[bad]["fetch_error"]
    assert {e["source_id"] for e in out.json()["entries"]} == {good}
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and bad in r.getMessage()]
    assert warned and all(TOKEN not in r.getMessage() for r in caplog.records)


async def test_a_refresh_does_not_write_onto_a_source_re_addressed_meanwhile(
    db, admin, source_fixture, monkeypatch
):
    """The address changes after the fetch started: the catalogue fetched from the old address
    must not be stored under the new one."""
    from backend.definitions import fetch

    real = fetch.fetch_bytes
    async with client_for(make_app(admin)) as client:
        sid = (await _create(client)).json()["id"]

        async def readdress_after(base_url, token, relative, max_bytes):
            data = await real(base_url, token, relative, max_bytes)
            row = (
                await db.execute(select(DefinitionSource).where(DefinitionSource.id == sid))
            ).scalar_one()
            row.base_url = "https://elsewhere.example.test/d"
            await db.flush()
            return data

        monkeypatch.setattr(fetch, "fetch_bytes", readdress_after)
        await client.post(f"{SOURCES}/{sid}/refresh")
    row = (
        await db.execute(select(DefinitionSource).where(DefinitionSource.id == sid))
    ).scalar_one()
    assert row.catalog is None and row.fetched_at is None
