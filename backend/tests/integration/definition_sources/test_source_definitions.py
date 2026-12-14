"""A source's definitions: the cached catalogue of ONE source, enabled or not, and
the Admin Assistant's ``list_source_definitions`` over the same service. It never fetches."""

from __future__ import annotations

import uuid

import pytest

from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    SERVICES,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import fixture_files
from backend.tests.fixtures.definitions_source import BASE_URL, bump
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio


def _url(sid) -> str:
    return f"{SOURCES}/{sid}/definitions"


async def _ready(client, name="Acme mirror") -> str:
    created = await client.post(SOURCES, json={"display_name": name, "base_url": BASE_URL})
    sid = created.json()["id"]
    assert (await client.post(f"{SOURCES}/{sid}/refresh")).json()["fetch_error"] is None
    return sid


async def test_it_is_admin_only_and_an_unknown_source_is_404(db, admin):
    user = await make_user(db)
    async with client_for(make_app(user, admin=False)) as client:
        assert (await client.get(_url(uuid.uuid4()))).status_code == 403
    async with client_for(make_app(admin)) as client:
        assert (await client.get(_url(uuid.uuid4()))).status_code == 404


async def test_a_never_fetched_source_has_no_definitions_and_nothing_is_fetched(
    db, admin, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = (
            await client.post(SOURCES, json={"display_name": "Fresh", "base_url": BASE_URL})
        ).json()["id"]
        out = await client.get(_url(sid))
    assert out.status_code == 200
    assert out.json() == {
        "source_id": sid,
        "enabled": True,
        "fetched_at": None,
        "fetch_error": None,
        "definitions": [],
    }
    assert source_fixture.requests == []


async def test_the_cached_definitions_sorted_with_versions_and_reasons_and_no_network(
    db, admin, source_fixture
):
    smb = fixture_files("smb_share_py")
    source_fixture.add_version(bump(smb, "1.1.0"))
    source_fixture.add_version(bump(smb, "1.1.0-rc.1"))
    source_fixture.add_version(
        bump(smb, "2.0.0"), requires={"definition_schema": 1, "context_api": 99}
    )
    source_fixture.add_version(
        bump(smb, "3.0.0"), requires={"definition_schema": 7, "context_api": 1}
    )
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        calls = len(source_fixture.requests)
        body = (await client.get(_url(sid))).json()
        assert len(source_fixture.requests) == calls
    assert body["enabled"] is True and body["fetched_at"] and body["fetch_error"] is None
    keys = [(d["kind"], d["name"].lower()) for d in body["definitions"]]
    assert keys == sorted(keys) and len(keys) == 4
    smb_def = next(d for d in body["definitions"] if d["id"] == "smb-share")
    reasons = {v["version"]: (v["compatible"], v["reason"]) for v in smb_def["versions"]}
    assert reasons["1.0.0"] == (True, None)
    assert reasons["2.0.0"] == (False, "context_api_unsupported")
    assert reasons["3.0.0"] == (False, "definition_schema_unsupported")
    order = [v["version"] for v in smb_def["versions"]]
    assert order.index("3.0.0") < order.index("2.0.0") < order.index("1.1.0")
    assert order.index("1.1.0-rc.1") > order.index("1.1.0")  # pre-releases after releases


async def test_imported_as_with_and_without_update_and_a_disabled_source_offers_none(
    db, admin, source_fixture
):
    smb = fixture_files("smb_share_py")
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        server_id = (
            await client.post(
                f"{DEFS}/catalog/use",
                json={
                    "source_id": sid,
                    "kind": "service",
                    "definition_id": "smb-share",
                    "version": "1.0.0",
                    "display_name": "Shares",
                },
            )
        ).json()["server_id"]

        def smb_entry(body):
            return next(d for d in body["definitions"] if d["id"] == "smb-share")

        body = (await client.get(_url(sid))).json()
        assert smb_entry(body)["imported_as"] == [
            {
                "server_id": server_id,
                "display_name": "Shares",
                "version": "1.0.0",
                "update_available": None,
            }
        ]
        other = next(d for d in body["definitions"] if d["id"] != "smb-share")
        assert other["imported_as"] == []

        source_fixture.add_version(bump(smb, "1.1.0", _code="# v1.1\n"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        calls = len(source_fixture.requests)
        body = (await client.get(_url(sid))).json()
        assert smb_entry(body)["imported_as"][0]["update_available"] == "1.1.0"
        assert len(source_fixture.requests) == calls
        assert (await client.get(f"{SERVICES}/{server_id}")).status_code == 200

        await client.patch(f"{SOURCES}/{sid}", json={"enabled": False})
        body = (await client.get(_url(sid))).json()
        assert body["enabled"] is False
        assert smb_entry(body)["imported_as"][0]["update_available"] is None
        assert smb_entry(body)["imported_as"][0]["display_name"] == "Shares"
        assert len(source_fixture.requests) == calls


async def test_a_failed_fetch_keeps_the_cache_and_shows_the_error(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        source_fixture.index_override = b"not json"
        assert (await client.post(f"{SOURCES}/{sid}/refresh")).json()["fetch_error"]
        body = (await client.get(_url(sid))).json()
    assert body["fetch_error"] and len(body["definitions"]) == 4 and body["fetched_at"]


async def test_the_assistant_tool_returns_the_same_data_and_asks_nothing(db, admin, source_fixture):
    me = make_actor(admin, is_admin=True)
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        calls = len(source_fixture.requests)
        route = (await client.get(_url(sid))).json()
    asked = Asked()
    out = await run_tool("list_source_definitions", {"source_id": sid}, me, confirm_cb=asked)
    assert out.status == "success", out.error
    assert out.data == route
    assert asked.cards == [] and len(source_fixture.requests) == calls
    missing = await run_tool("list_source_definitions", {"source_id": str(uuid.uuid4())}, me)
    assert missing.status == "error"


async def test_a_record_updated_to_a_newer_version_is_listed_once_at_its_newest_import(
    db, admin, source_fixture
):
    smb = fixture_files("smb_share_py")
    async with client_for(make_app(admin)) as client:
        sid = await _ready(client)
        server_id = (
            await client.post(
                f"{DEFS}/catalog/use",
                json={
                    "source_id": sid,
                    "kind": "service",
                    "definition_id": "smb-share",
                    "version": "1.0.0",
                    "display_name": "Shares",
                },
            )
        ).json()["server_id"]
        source_fixture.add_version(bump(smb, "1.1.0", _code="# v1.1\n"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        updated = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert updated.status_code == 200, updated.text
        body = (await client.get(_url(sid))).json()
    entry = next(d for d in body["definitions"] if d["id"] == "smb-share")
    assert entry["imported_as"] == [
        {
            "server_id": server_id,
            "display_name": "Shares",
            "version": "1.1.0",
            "update_available": None,
        }
    ]
