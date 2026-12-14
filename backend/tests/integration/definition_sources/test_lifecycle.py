"""The process lifecycle in definitions: export writes it, import reads it
(a definition that does not say gets the runtime's default for a NEW record), a code service
cannot ask for ``per_user`` (the service layer's own named refusal, in definition terms), and the
An update lists it as ONE settings group that is applied explicitly - and never reads an older
definition that does not state it as a request to change the record's own."""

from __future__ import annotations

import io
import zipfile

import pytest
import yaml

from backend.tests.fixtures.definition_source_app import (
    DEFS,
    SERVICES,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import STDIO_FIXTURES, fixture_files, zip_files
from backend.tests.fixtures.definitions_source import BASE_URL, bump

pytestmark = pytest.mark.asyncio

(STDIO,) = STDIO_FIXTURES


def _upload(data: bytes) -> dict:
    return {"file": ("definition.zip", data, "application/zip")}


def _definition_of(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def _source(client) -> str:
    created = await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
    sid = created.json()["id"]
    await client.post(f"{SOURCES}/{sid}/refresh")
    return sid


async def _use(client, sid: str, version: str = "1.0.0") -> str:
    used = await client.post(
        f"{DEFS}/catalog/use",
        json={
            "source_id": sid,
            "kind": "service",
            "definition_id": "mcp-time",
            "version": version,
        },
    )
    assert used.status_code == 201, used.text
    return used.json()["server_id"]


async def test_a_definition_that_does_not_say_gets_the_runtimes_default_when_imported_new(
    db, admin
):
    async with client_for(make_app(admin)) as client:
        imported = await client.post(f"{DEFS}/import", files=_upload(_zip(fixture_files(STDIO))))
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{SERVICES}/{imported.json()['server_id']}")).json()
        assert got["lifecycle"] == "per_user"  # a NEW stdio service keeps a process per employee
        assert (got["session_idle_seconds"], got["session_max_lifetime_seconds"]) == (600, 3600)
        assert got["max_warm_sessions"] == 5

        code = await client.post(
            f"{DEFS}/import", files=_upload(_zip(fixture_files("smb_share_py")))
        )
        assert code.status_code == 201, code.text
        code_got = (await client.get(f"{SERVICES}/{code.json()['server_id']}")).json()
        assert code_got["lifecycle"] == "per_call"


def _zip(files: dict[str, bytes]) -> bytes:
    return zip_files(files)


async def test_export_writes_the_lifecycle_and_a_reimport_keeps_it(db, admin):
    async with client_for(make_app(admin)) as client:
        imported = await client.post(f"{DEFS}/import", files=_upload(_zip(fixture_files(STDIO))))
        server_id = imported.json()["server_id"]
        patched = await client.patch(
            f"{SERVICES}/{server_id}",
            json={"lifecycle": "per_call", "session_idle_seconds": 120, "max_warm_sessions": 3},
        )
        assert patched.status_code == 200, patched.text
        exported = await client.get(f"{SERVICES}/{server_id}/export")
        document = _definition_of(exported.content)
        assert document["lifecycle"] == "per_call"
        assert (document["session_idle_seconds"], document["max_warm_sessions"]) == (120, 3)

        again = await client.post(
            f"{DEFS}/import", files=_upload(exported.content), data={"display_name": "Again"}
        )
        assert again.status_code == 201, again.text
        got = (await client.get(f"{SERVICES}/{again.json()['server_id']}")).json()
        assert (got["lifecycle"], got["session_idle_seconds"], got["max_warm_sessions"]) == (
            "per_call",
            120,
            3,
        )


async def test_a_code_definition_asking_for_per_user_is_refused_by_name(db, admin):
    files = bump(fixture_files("smb_share_py"), "1.0.0", lifecycle="per_user")
    async with client_for(make_app(admin)) as client:
        for path in ("preview", "import"):
            refused = await client.post(f"{DEFS}/{path}", files=_upload(_zip(files)))
            assert refused.status_code == 422, refused.text
            detail = refused.json()["detail"]
            assert detail["code"] == "lifecycle_not_supported"
        stdio = bump(fixture_files(STDIO), "1.0.0", lifecycle="per_conversation")
        bad = await client.post(f"{DEFS}/import", files=_upload(_zip(stdio)))
        assert bad.status_code == 422  # not a value yet


async def test_the_update_lists_the_lifecycle_as_one_group_and_applies_it_on_request(
    db, admin, source_fixture
):
    files = fixture_files(STDIO)
    source_fixture.add_version(files)
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _use(client, sid)
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["lifecycle"] == "per_user"

        # An older definition that says nothing about the lifecycle asks for no change.
        source_fixture.add_version(bump(files, "1.0.1"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        quiet = await client.get(f"{SERVICES}/{server_id}/update-preview")
        assert "lifecycle" not in {c["field"] for c in quiet.json()["setting_changes"]}

        newer = bump(
            files, "1.1.0", lifecycle="per_call", session_idle_seconds=120, max_warm_sessions=2
        )
        source_fixture.add_version(newer)
        await client.post(f"{SOURCES}/{sid}/refresh")
        preview = await client.get(f"{SERVICES}/{server_id}/update-preview")
        changes = {c["field"]: c for c in preview.json()["setting_changes"]}
        assert changes["lifecycle"]["label"] == "Process lifecycle"
        assert "a process per employee" in changes["lifecycle"]["before"]
        assert "a fresh process per call" in changes["lifecycle"]["after"]
        assert (
            "120 s" in changes["lifecycle"]["after"] and "up to 2" in changes["lifecycle"]["after"]
        )

        await client.post(f"{SERVICES}/{server_id}/update", json={"version": "1.1.0"})
        untouched = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert untouched["lifecycle"] == "per_user"  # a live setting: never applied with the draft

        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["lifecycle"]},
        )
        assert applied.status_code == 200, applied.text
        assert "lifecycle" not in {c["field"] for c in applied.json()["setting_changes"]}
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert (got["lifecycle"], got["session_idle_seconds"], got["max_warm_sessions"]) == (
            "per_call",
            120,
            2,
        )
        # Now the record is per-call: the older definition that says nothing still asks for no
        # change (it never reads as "back to the runtime's default").
        older = await client.get(
            f"{SERVICES}/{server_id}/update-preview", params={"version": "1.0.1"}
        )
        assert older.status_code == 200, older.text
        assert "lifecycle" not in {c["field"] for c in older.json()["setting_changes"]}
