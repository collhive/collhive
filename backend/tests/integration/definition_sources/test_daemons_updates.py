"""Daemons in an update from a newer definition version: a change is a live-setting group
(``daemons``) listed with before and after, applied only when asked, and an older definition that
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


async def test_a_daemons_change_is_a_setting_group_applied_explicitly_and_removed_by_absence(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)

        out = await _update(client, source_fixture, sid, server_id, _v11(daemons=[DAEMON]))
        assert out.status_code == 200, out.text
        daemons = next(c for c in out.json()["setting_changes"] if c["field"] == "daemons")
        assert daemons["before"] == "none"
        assert "searxng: run.sh" in daemons["after"] and "port 8888" in daemons["after"]
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["daemons"] is None

        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["daemons"]},
        )
        assert applied.status_code == 200, applied.text
        assert "daemons" not in [c["field"] for c in applied.json()["setting_changes"]]
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert [d["name"] for d in got["daemons"]] == ["searxng"]

        again = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["daemons"]},
        )
        assert again.status_code == 422
        assert again.json()["detail"]["code"] == "setting_not_changed"

        # A change to the spec (here an env value) is detected too.
        changed = {**DAEMON, "env": {"A": "1"}}
        source_fixture.add_version(bump(_v11(daemons=[changed]), "1.2.0", daemons=[changed]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert "daemons" in [c["field"] for c in shown.json()["setting_changes"]]

        # A newer version that states none removes them, once applied.
        source_fixture.add_version(bump(_v11(), "1.3.0"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        gone = await client.post(f"{SERVICES}/{server_id}/update", json={})
        change = next(c for c in gone.json()["setting_changes"] if c["field"] == "daemons")
        assert change["after"] == "none"
        await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.3.0", "fields": ["daemons"]},
        )
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["daemons"] is None
