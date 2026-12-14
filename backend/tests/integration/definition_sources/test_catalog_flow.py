"""Catalogue -> preview -> use, for both kinds.

A source is served by ``SourceFixture`` through the real guarded fetcher. The files are verified
against the catalogue's size and sha256, then go through the preview and import.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from sqlalchemy import func, select

from backend.db.constants import AdminActionType
from backend.db.models.configuration import McpServer
from backend.db.models.services import DefinitionImport
from backend.definitions import fetch
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    ENVS,
    SERVICES,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import fixture_files
from backend.tests.fixtures.definitions_source import (
    BASE_URL,
    TOKEN,
    bump,
    sha,
)

pytestmark = pytest.mark.asyncio


async def _ready(client, name="Acme mirror") -> str:
    created = await client.post(SOURCES, json={"display_name": name, "base_url": BASE_URL})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert (await client.post(f"{SOURCES}/{sid}/refresh")).json()["fetch_error"] is None
    return sid


def _pick(sid, definition_id="smb-share", kind="service", version="1.0.0"):
    return {"source_id": sid, "kind": kind, "definition_id": definition_id, "version": version}


async def _servers(db) -> int:
    return (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()


async def test_preview_downloads_exactly_the_listed_files_and_writes_nothing(
    db, admin, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        before, requests = await _servers(db), len(source_fixture.requests)
        out = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid))
        assert out.status_code == 200, out.text
        shown = out.json()
        assert shown["kind"] == "service" and shown["id"] == "smb-share" and shown["compatible"]
        assert shown["source"] == fixture_files("smb_share_py")["service.py"].decode()
        assert {f["path"] for f in shown["files"]} == {"definition.yaml", "README.md", "service.py"}
        assert await _servers(db) == before
    fetched = source_fixture.fetched_paths()[requests:]
    assert sorted(fetched) == sorted(
        f"services/smb-share/1.0.0/{n}" for n in ("README.md", "definition.yaml", "service.py")
    )


async def test_a_hash_mismatch_is_refused_by_name_and_nothing_is_created(db, admin, source_fixture):
    files = fixture_files("smb_share_py")
    tampered = bump(files, "1.0.1")
    source_fixture.add_version(tampered, listed_hashes={"service.py": sha(b"something else")})
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        before = await _servers(db)
        for route in ("preview", "use"):
            out = await client.post(f"{DEFS}/catalog/{route}", json=_pick(sid, version="1.0.1"))
            assert out.status_code == 422, (route, out.text)
            detail = out.json()["detail"]
            assert (detail["code"], detail["field"]) == ("file_hash_mismatch", "service.py")
        assert await _servers(db) == before


@pytest.mark.parametrize("delta", [-3, 3])
async def test_a_size_mismatch_is_refused_by_name(db, admin, source_fixture, delta):
    files = bump(fixture_files("smb_share_py"), "1.0.2")
    source_fixture.add_version(files, listed_sizes={"service.py": len(files["service.py"]) + delta})
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        out = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid, version="1.0.2"))
    assert out.status_code == 422
    assert out.json()["detail"]["code"] == "file_size_mismatch"
    assert out.json()["detail"]["field"] == "service.py"


async def test_an_oversize_file_is_cut_off_while_streaming(db, admin, source_fixture):
    files = bump(fixture_files("smb_share_py"), "1.0.3")
    path = source_fixture.add_version(files)
    pulled = {"n": 0}

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                pulled["n"] += 1
                if pulled["n"] > 1000:  # a regression fails here instead of hanging
                    raise AssertionError("the body was drained past the cap")
                yield b"x" * 4096
                await asyncio.sleep(0)

    source_fixture.overrides[f"/pub/{path}/service.py"] = httpx.Response(200, stream=Endless())
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        out = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid, version="1.0.3"))
    assert out.status_code == 422 and out.json()["detail"]["code"] == "file_size_mismatch"
    assert pulled["n"] < 200  # stopped near the listed size, never drained


async def test_a_cross_origin_redirect_is_refused_and_the_token_never_leaves(
    db, admin, source_fixture, monkeypatch
):
    path = source_fixture.add_version(bump(fixture_files("smb_share_py"), "1.0.4"))
    source_fixture.overrides[f"/pub/{path}/service.py"] = httpx.Response(
        302, headers={"location": "https://evil.example.test/service.py"}
    )
    source_fixture.required_token = TOKEN
    seen_hosts: list[str] = []
    original = httpx.MockTransport(source_fixture)

    class Spy(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            seen_hosts.append(request.headers["host"])
            return await original.handle_async_request(request)

    monkeypatch.setattr(fetch, "_transport_factory", lambda: Spy())
    async with client_for(make_app(admin)) as client:
        sid = await _ready_with_token(client)
        out = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid, version="1.0.4"))
    assert out.status_code == 422 and out.json()["detail"]["code"] == "fetch_failed"
    assert "another address" in out.json()["detail"]["message"]
    assert TOKEN not in out.text
    assert "evil.example.test" not in seen_hosts


async def _ready_with_token(client) -> str:
    created = await client.post(SOURCES, json={"display_name": "Private", "base_url": BASE_URL})
    sid = created.json()["id"]
    await client.put(f"{SOURCES}/{sid}/token", json={"token": TOKEN})
    assert (await client.post(f"{SOURCES}/{sid}/refresh")).json()["fetch_error"] is None
    return sid


async def test_the_token_goes_on_every_download_to_the_sources_origin_only(
    db, admin, audit, source_fixture, caplog
):
    caplog.set_level(logging.DEBUG)
    source_fixture.required_token = TOKEN
    async with client_for(make_app(admin)) as client:
        sid = await _ready_with_token(client)
        out = await client.post(f"{DEFS}/catalog/use", json=_pick(sid))
        assert out.status_code == 201, out.text
        assert TOKEN not in out.text
    assert all(
        r.headers["authorization"] == f"Bearer {TOKEN}" and r.headers["host"] == "defs.example.test"
        for r in source_fixture.requests
    )
    assert TOKEN not in audit.text()
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


async def test_a_file_that_is_not_the_listed_definition_is_refused(db, admin, source_fixture):
    """The yaml inside names another id than the catalogue entry that lists it."""
    other = bump(fixture_files("smb_share_py"), "9.0.0", id="not-smb")
    path = source_fixture.add_version(other)
    # List the files of "not-smb" under the smb-share entry as 9.0.0.
    source_fixture.catalog[("service", "smb-share")]["versions"]["9.0.0"] = {
        **source_fixture.catalog[("service", "not-smb")]["versions"]["9.0.0"],
    }
    del source_fixture.catalog[("service", "not-smb")]
    assert path
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        out = await client.post(f"{DEFS}/catalog/use", json=_pick(sid, version="9.0.0"))
    assert out.status_code == 422 and out.json()["detail"]["code"] == "definition_mismatch"


async def test_an_incompatible_version_cannot_be_previewed_or_used(db, admin, source_fixture):
    source_fixture.add_version(
        bump(fixture_files("smb_share_py"), "2.0.0"),
        requires={"definition_schema": 1, "context_api": 99},
    )
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        before = await _servers(db)
        for route in ("preview", "use"):
            out = await client.post(f"{DEFS}/catalog/{route}", json=_pick(sid, version="2.0.0"))
            assert out.status_code == 422
            assert out.json()["detail"]["code"] == "version_unavailable"
        assert await _servers(db) == before


async def test_picks_that_the_catalogue_does_not_hold_are_refused(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        created = await client.post(SOURCES, json={"display_name": "Fresh", "base_url": BASE_URL})
        sid = created.json()["id"]
        # Never refreshed: nothing is fetched on a preview, so there is nothing to pick from.
        not_loaded = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid))
        assert not_loaded.json()["detail"]["code"] == "catalog_not_loaded"
        assert source_fixture.requests == []

        await client.post(f"{SOURCES}/{sid}/refresh")
        for bad in (
            _pick(sid, definition_id="nope"),
            _pick(sid, version="7.7.7"),
            _pick(sid, kind="workspace"),  # smb-share is a service
        ):
            out = await client.post(f"{DEFS}/catalog/preview", json=bad)
            assert out.json()["detail"]["code"] == "catalog_entry_not_found"
        import uuid

        assert (
            await client.post(f"{DEFS}/catalog/preview", json=_pick(str(uuid.uuid4())))
        ).status_code == 404
        await client.patch(f"{SOURCES}/{sid}", json={"enabled": False})
        off = await client.post(f"{DEFS}/catalog/preview", json=_pick(sid))
        assert off.json()["detail"]["code"] == "source_disabled"


async def test_use_creates_a_disabled_unpublished_service_with_the_source_as_provenance(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        out = await client.post(
            f"{DEFS}/catalog/use", json={**_pick(sid), "display_name": "Our file shares"}
        )
        assert out.status_code == 201, out.text
        server_id = out.json()["server_id"]
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        taken = await client.post(
            f"{DEFS}/catalog/use", json={**_pick(sid), "display_name": "our FILE shares"}
        )
        assert taken.status_code == 409
        assert taken.json()["detail"]["code"] == "display_name_taken"
    assert got["display_name"] == "Our file shares"
    assert got["enabled"] is False and got["published_revision"] is None
    assert got["latest_revision"]["status"] == "queued"
    origin = got["imported_from"]
    assert origin["source"] == BASE_URL and origin["source_id"] == sid
    assert origin["source_name"] == "Acme mirror" and origin["action"] == "import"
    assert origin["definition_id"] == "smb-share" and origin["definition_version"] == "1.0.0"
    listed = {f["path"]: f["sha256"] for f in origin["files"]}
    assert listed == {
        n: sha(d) for n, d in fixture_files("smb_share_py").items()
    }  # the hashes the catalogue listed
    (event,) = audit.of(AdminActionType.DEFINITION_IMPORTED)
    assert event.source_id == sid and event.source == BASE_URL
    assert fixture_files("smb_share_py")["service.py"].decode() not in audit.text()


async def test_use_creates_a_disabled_workspace(db, admin, audit, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        preview = await client.post(
            f"{DEFS}/catalog/preview", json=_pick(sid, "text-tools", "workspace")
        )
        assert preview.json()["needs"]["tools"] == ["count_words", "count_matches"]
        out = await client.post(f"{DEFS}/catalog/use", json=_pick(sid, "text-tools", "workspace"))
        assert out.status_code == 201 and out.json()["kind"] == "workspace"
        got = (await client.get(f"{ENVS}/{out.json()['server_id']}")).json()
    assert got["enabled"] is False and got["imported_from"]["source_id"] == sid
    assert got["imported_from"]["source"] == BASE_URL


async def test_the_catalogue_shows_imported_as_and_the_update_without_fetching(
    db, admin, source_fixture
):
    smb = fixture_files("smb_share_py")
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        out = await client.post(
            f"{DEFS}/catalog/use", json={**_pick(sid), "display_name": "Shares"}
        )
        server_id = out.json()["server_id"]
        entries = (await client.get(f"{DEFS}/catalog")).json()["entries"]
        entry = next(e for e in entries if e["id"] == "smb-share")
        assert entry["imported_as"] == [
            {
                "server_id": server_id,
                "display_name": "Shares",
                "version": "1.0.0",
                "update_available": None,
            }
        ]
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["update_available"] is None

        # The source publishes 1.1.0; nothing knows until the catalogue is refreshed.
        source_fixture.add_version(bump(smb, "1.1.0", _code="# v1.1\n"))
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["update_available"] is None

        await client.post(f"{SOURCES}/{sid}/refresh")
        calls = len(source_fixture.requests)
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        listed = [s for s in (await client.get(SERVICES)).json() if s["id"] == server_id][0]
        assert got["update_available"] == {
            "version": "1.1.0",
            "source_id": sid,
            "source_name": "Acme mirror",
        }
        assert listed["update_available"] == got["update_available"]
        # Computed from the cache alone: reading records made no network call.
        assert len(source_fixture.requests) == calls
        entry = next(
            e
            for e in (await client.get(f"{DEFS}/catalog")).json()["entries"]
            if e["id"] == "smb-share"
        )
        assert entry["imported_as"][0]["update_available"] == "1.1.0"
        assert len(source_fixture.requests) == calls  # still fresh: no refetch either

        # A disabled source offers no update.
        await client.patch(f"{SOURCES}/{sid}", json={"enabled": False})
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["update_available"] is None

        # Deleting the source keeps the record and its provenance; no update, no source id.
        await client.patch(f"{SOURCES}/{sid}", json={"enabled": True})
        await client.delete(f"{SOURCES}/{sid}")
        after = (await client.get(f"{SERVICES}/{server_id}")).json()
    assert after["update_available"] is None
    assert after["imported_from"]["source_id"] is None
    assert after["imported_from"]["source"] == BASE_URL
    assert (await db.execute(select(func.count()).select_from(DefinitionImport))).scalar_one() == 1


async def test_incompatible_and_older_versions_are_never_offered_as_updates(
    db, admin, source_fixture
):
    smb = fixture_files("smb_share_py")
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        server_id = (
            await client.post(f"{DEFS}/catalog/use", json={**_pick(sid), "display_name": "S"})
        ).json()["server_id"]
        source_fixture.add_version(
            bump(smb, "3.0.0"), requires={"definition_schema": 1, "context_api": 99}
        )
        source_fixture.add_version(bump(smb, "1.1.0-rc.1"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["update_available"] is None


async def test_a_stdio_mcp_definition_is_listed_previewed_and_used_like_any_service(
    db, admin, source_fixture
):
    """The catalogue needs nothing for a service that runs an existing MCP
    server beyond accepting it - the launch spec is its entry file."""
    from backend.tests.fixtures.definitions import STDIO_FIXTURES

    (name,) = STDIO_FIXTURES
    files = fixture_files(name)
    source_fixture.add_version(files)
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        listed = await client.get(f"{DEFS}/catalog")
        assert listed.status_code == 200, listed.text
        assert "mcp-time" in {e["id"] for e in listed.json()["entries"]}

        pick = _pick(sid, definition_id="mcp-time")
        shown = await client.post(f"{DEFS}/catalog/preview", json=pick)
        assert shown.status_code == 200, shown.text
        assert shown.json()["entry"] == "launch.yaml"
        assert shown.json()["source"] == files["launch.yaml"].decode()
        assert shown.json()["needs"]["pip_packages"] == ["mcp-server-time==2026.10.28"]

        used = await client.post(f"{DEFS}/catalog/use", json=pick)
        assert used.status_code == 201, used.text
        got = (await client.get(f"{SERVICES}/{used.json()['server_id']}")).json()
    assert got["runtime"] == "stdio_mcp" and got["enabled"] is False
    assert got["imported_from"]["source_id"] == sid
