"""Daemons in an update from a newer definition version: they ride with the revision, like the
code, so a change is listed with the draft's changes (before and after) and saved into the new
unpublished revision with the code; it is not a live-setting group. An older definition that
cannot state them never reads as asking to remove them."""

from __future__ import annotations

import pytest

from backend.tests.fixtures.definition_source_app import SERVICES, SOURCES, client_for, make_app
from backend.tests.fixtures.definitions_source import bump
from backend.tests.integration.definition_sources.test_updates import (
    _import_service,
    _source,
    smb_v11,
)

pytestmark = pytest.mark.asyncio

DAEMON = {"name": "searxng", "command": ["run.sh"], "ready": {"port": 8888}}


def _v11(**extra):
    return smb_v11(
        requires={"definition_schema": 1, "context_api": 3},
        call_timeout_seconds=60,
        **extra,
    )


async def _update(client, source_fixture, sid, server_id, version_files):
    source_fixture.add_version(version_files)
    await client.post(f"{SOURCES}/{sid}/refresh")
    return await client.post(f"{SERVICES}/{server_id}/update", json={})


async def test_a_daemons_change_goes_into_the_draft_with_the_code_and_is_removed_by_absence(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)

        source_fixture.add_version(_v11(daemons=[DAEMON]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        # The preview lists it with the draft's changes (code, packages), not the live settings.
        preview = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        shown = next(c for c in preview["package_changes"] if c["field"] == "daemons")
        assert shown["before"] == "none"
        assert "searxng: run.sh" in shown["after"] and "port 8888" in shown["after"]
        assert "daemons" not in [c["field"] for c in preview["setting_changes"]]

        out = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert out.status_code == 200, out.text
        assert out.json()["revision_id"] is not None  # a new unpublished revision
        assert "daemons" not in [c["field"] for c in out.json()["setting_changes"]]
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert [d["name"] for d in got["daemons"]] == ["searxng"]
        assert got["has_unpublished_changes"] is True

        # No longer a live-setting group.
        refused = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["daemons"]},
        )
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "setting_unknown"

        # A change to the spec (here an env value) is detected too, and is a new revision.
        changed = {**DAEMON, "env": {"A": "1"}}
        source_fixture.add_version(bump(_v11(daemons=[changed]), "1.2.0", daemons=[changed]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        assert "daemons" in [c["field"] for c in shown["package_changes"]]

        # A newer version of a CollHive that knows daemons, stating none, removes them from the
        # draft; an older definition (context API below 3) leaves the draft's alone.
        source_fixture.add_version(bump(_v11(), "1.3.0"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        gone = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        change = next(c for c in gone["package_changes"] if c["field"] == "daemons")
        assert change["after"] == "none"
        await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["daemons"] is None


FILE = {
    "url": "https://example.com/searxng-1.0.tar.gz",
    "sha256": "a" * 64,
    "path": "/opt/searxng",
    "unpack": True,
    "strip_components": 1,
}


async def test_a_files_change_goes_into_the_draft_with_the_code_and_is_removed_by_absence(
    db, admin, audit, source_fixture
):
    """Build-time files ride with the draft like the packages: listed with the draft's changes,
    saved into the new unpublished revision (a files-only change is publishable), removed by a
    context API 3 definition that states none, and left alone by an older definition."""
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)

        source_fixture.add_version(_v11(files=[FILE]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        preview = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        shown = next(c for c in preview["package_changes"] if c["field"] == "files./opt/searxng")
        assert shown["before"] == "(none)"
        assert "searxng-1.0.tar.gz · example.com · /opt/searxng" in shown["after"]
        assert "files./opt/searxng" not in [c["field"] for c in preview["setting_changes"]]

        out = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert out.status_code == 200, out.text
        assert out.json()["revision_id"] is not None  # a new unpublished revision
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert [f["path"] for f in got["files"]] == ["/opt/searxng"]
        assert got["has_unpublished_changes"] is True

        # A new hash for the same file reads "new version".
        moved = {**FILE, "sha256": "c" * 64}
        source_fixture.add_version(bump(_v11(files=[moved]), "1.2.0", files=[moved]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        change = next(c for c in shown["package_changes"] if c["field"] == "files./opt/searxng")
        assert "new version" in change["after"]

        # A definition of context API 3 that states none removes them from the draft.
        source_fixture.add_version(bump(_v11(), "1.3.0"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        gone = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        change = next(c for c in gone["package_changes"] if c["field"] == "files./opt/searxng")
        assert change["after"] == "(none)"
        await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["files"] == []


async def test_a_definition_older_than_files_leaves_the_drafts_files_alone(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        source_fixture.add_version(_v11(files=[FILE]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        await client.post(f"{SERVICES}/{server_id}/update", json={})

        older = bump(
            smb_v11(requires={"definition_schema": 1, "context_api": 2}, call_timeout_seconds=60),
            "1.4.0",
        )
        source_fixture.add_version(older)
        await client.post(f"{SOURCES}/{sid}/refresh")
        preview = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        assert not [c for c in preview["package_changes"] if c["field"].startswith("files.")]
        await client.post(f"{SERVICES}/{server_id}/update", json={})
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert [f["path"] for f in got["files"]] == ["/opt/searxng"]
