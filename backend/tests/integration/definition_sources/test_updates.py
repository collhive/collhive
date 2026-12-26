"""Update from definition: a record imported from a source is offered a
newer version from the source's cached catalogue, reviewed as a diff, and applied as an unpublished
draft (a service) or one audited PATCH (a workspace). Live settings of a service are listed, never
applied with the draft."""

from __future__ import annotations

import uuid

import pytest
import yaml
from sqlalchemy import func, select

from backend.db.constants import AdminActionType
from backend.db.models.services import DefinitionImport
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    ENVS,
    SERVICES,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import fixture_files
from backend.tests.fixtures.definitions_source import BASE_URL, bump
from backend.tests.fixtures.service_calls import SEARCH_TOOL, finish_revision
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio

OLD_CODE = fixture_files("smb_share_py")["service.py"]
NEW_CODE = "# smb v1.1.0\n" + OLD_CODE.decode()


def smb_v11(**extra):
    document = yaml.safe_load(fixture_files("smb_share_py")["definition.yaml"])
    document["pip_packages"] = ["smbprotocol>=1.15,<2", "pyspnego>=0.10"]
    document["network_allowlist"] = ["files.example.com:445", "files2.example.com:445"]
    document["call_timeout_seconds"] = 90
    document["secrets"] = ["SMB_DOMAIN"]
    document.update(extra)
    return bump(
        fixture_files("smb_share_py"),
        "1.1.0",
        _code=NEW_CODE,
        **{k: v for k, v in document.items() if k not in ("version",)},
    )


async def _import_service(client, sid, name="Shares"):
    out = await client.post(
        f"{DEFS}/catalog/use",
        json={
            "source_id": sid,
            "kind": "service",
            "definition_id": "smb-share",
            "version": "1.0.0",
            "display_name": name,
        },
    )
    assert out.status_code == 201, out.text
    return out.json()["server_id"]


async def _source(client) -> str:
    created = await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
    sid = created.json()["id"]
    await client.post(f"{SOURCES}/{sid}/refresh")
    return sid


async def _publish_first(db, client, server_id):
    got = (await client.get(f"{SERVICES}/{server_id}")).json()
    await finish_revision(
        db, uuid.UUID(server_id), source=got["source"], image_hash=got["image_hash"],
        tools=[SEARCH_TOOL], minutes=1, publish=True,
    )  # fmt: skip
    return (await client.get(f"{SERVICES}/{server_id}")).json()


async def test_every_update_route_is_admin_only(db):
    user = await make_user(db)
    sid = uuid.uuid4()
    async with client_for(make_app(user, admin=False)) as client:
        for kind, base in (("services", SERVICES), ("environments", ENVS)):
            assert (await client.get(f"{base}/{sid}/update-preview")).status_code == 403, kind
            assert (await client.post(f"{base}/{sid}/update", json={})).status_code == 403, kind
        settings = await client.post(
            f"{SERVICES}/{sid}/update/settings", json={"version": "1.1.0", "fields": ["auth"]}
        )
        assert settings.status_code == 403


async def test_service_preview_shows_code_package_and_setting_differences_and_writes_nothing(
    db, admin, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        before = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert before["update_available"] is None

        source_fixture.add_version(smb_v11())
        await client.post(f"{SOURCES}/{sid}/refresh")
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["update_available"][
            "version"
        ] == "1.1.0"

        out = await client.get(f"{SERVICES}/{server_id}/update-preview")
        assert out.status_code == 200, out.text
        shown = out.json()
        assert (shown["current_version"], shown["new_version"]) == ("1.0.0", "1.1.0")
        assert shown["source_name"] == "Acme" and shown["definition_id"] == "smb-share"
        assert shown["code_changed"] is True
        assert "+# smb v1.1.0" in shown["code_diff"]["text"]
        packages = {c["field"]: c for c in shown["package_changes"]}
        assert set(packages) == {"pip_packages"}
        assert "pyspnego>=0.10" in packages["pip_packages"]["after"]
        settings = {c["field"] for c in shown["setting_changes"]}
        assert settings == {"network_allowlist", "call_timeout_seconds"}
        assert shown["secrets_missing"] == ["SMB_DOMAIN"]

        after = (await client.get(f"{SERVICES}/{server_id}")).json()
    assert after["source"] == before["source"]  # a preview wrote nothing
    assert after["latest_revision"]["id"] == before["latest_revision"]["id"]
    assert after["imported_from"]["id"] == before["imported_from"]["id"]


async def test_service_update_creates_an_unpublished_draft_and_leaves_live_settings(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        published = await _publish_first(db, client, server_id)
        source_fixture.add_version(smb_v11())
        await client.post(f"{SOURCES}/{sid}/refresh")

        out = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert out.status_code == 200, out.text
        body = out.json()
        got = (await client.get(f"{SERVICES}/{server_id}")).json()

        assert body["kind"] == "service" and body["version"] == "1.1.0"
        assert body["revision_id"] == got["latest_revision"]["id"]
        assert body["revision_id"] != published["latest_revision"]["id"]
        # The draft: the new code and packages, unpublished; employees still call the old one.
        assert got["source"] == NEW_CODE
        assert got["pip_packages"] == ["smbprotocol>=1.15,<2", "pyspnego>=0.10"]
        assert got["has_unpublished_changes"] is True
        assert got["published_revision"]["id"] == published["published_revision"]["id"]
        assert got["latest_revision"]["status"] == "queued"
        assert got["latest_build"]["status"] == "queued"
        # Live settings are untouched, and the response lists what differs.
        assert got["network_allowlist"] == published["network_allowlist"]
        assert got["call_timeout_seconds"] == published["call_timeout_seconds"]
        assert {c["field"] for c in body["setting_changes"]} == {
            "network_allowlist",
            "call_timeout_seconds",
        }
        assert got["enabled"] is published["enabled"]
        # Provenance: an update row, newer version, and nothing more on offer.
        origin = got["imported_from"]
        assert (origin["action"], origin["definition_version"]) == ("update", "1.1.0")
        assert origin["source_id"] == sid and origin["service_revision_id"] == body["revision_id"]
        assert got["update_available"] is None

    rows = (await db.execute(select(func.count()).select_from(DefinitionImport))).scalar_one()
    assert rows == 2
    (event,) = audit.of(AdminActionType.DEFINITION_UPDATED)
    assert (event.kind, event.server_id) == ("service", server_id)
    assert (event.definition_id, event.from_version, event.to_version) == (
        "smb-share",
        "1.0.0",
        "1.1.0",
    )
    assert event.source_id == sid
    assert sorted(event.settings_not_applied) == ["call_timeout_seconds", "network_allowlist"]
    assert NEW_CODE not in audit.text() and "smb v1.1.0" not in str(
        [c for c in audit.calls if c["action_type"] == AdminActionType.DEFINITION_UPDATED]
    )  # never the source text


async def test_service_settings_are_applied_one_group_at_a_time_and_explicitly(
    db, admin, audit, source_fixture
):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        source_fixture.add_version(smb_v11())
        await client.post(f"{SOURCES}/{sid}/refresh")
        await client.post(f"{SERVICES}/{server_id}/update", json={})
        revisions_before = (await client.get(f"{SERVICES}/{server_id}")).json()["latest_revision"]

        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["call_timeout_seconds"]},
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["applied"] == ["call_timeout_seconds"]
        assert [c["field"] for c in applied.json()["setting_changes"]] == ["network_allowlist"]
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert got["call_timeout_seconds"] == 90
        assert got["network_allowlist"] == ["files.example.com:445"]  # not asked, not applied
        # Settings are not versioned: no new revision.
        assert got["latest_revision"]["id"] == revisions_before["id"]

        for fields, code in (
            (["call_timeout_seconds"], "setting_not_changed"),
            (["nope"], "setting_unknown"),
        ):
            refused = await client.post(
                f"{SERVICES}/{server_id}/update/settings",
                json={"version": "1.1.0", "fields": fields},
            )
            assert refused.status_code == 422
            assert refused.json()["detail"]["code"] == code

        net = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["network_allowlist"]},
        )
        assert net.json()["setting_changes"] == []
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert got["network_allowlist"] == ["files.example.com:445", "files2.example.com:445"]
    events = audit.of(AdminActionType.DEFINITION_UPDATED)
    assert [getattr(e, "settings_applied", None) for e in events] == [
        None,
        ["call_timeout_seconds"],
        ["network_allowlist"],
    ]


async def test_an_oauth_setting_difference_is_one_auth_group(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        source_fixture.add_version(
            smb_v11(
                auth_type="static_api_key", credential_scope="per_user", credential_scheme="bearer",
                network_allowlist=["files.example.com:445"], call_timeout_seconds=60,
            )
        )  # fmt: skip
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{SERVICES}/{server_id}/update-preview")).json()
        assert [c["field"] for c in shown["setting_changes"]] == ["auth"]
        assert "basic" in shown["setting_changes"][0]["before"]
        assert "bearer" in shown["setting_changes"][0]["after"]
        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["auth"]},
        )
        assert applied.status_code == 200, applied.text
        assert (await client.get(f"{SERVICES}/{server_id}")).json()["credential_scheme"] == "bearer"


async def test_update_refusals(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)

        none = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert none.status_code == 422 and none.json()["detail"]["code"] == "update_not_available"
        assert (await client.get(f"{SERVICES}/{server_id}/update-preview")).status_code == 422

        assert (await client.post(f"{SERVICES}/{uuid.uuid4()}/update", json={})).status_code == 404

        # A record imported from a file has no source to update from.
        files = fixture_files("intranet_docs_py")
        from backend.tests.fixtures.definitions import zip_files

        filed = await client.post(
            f"{DEFS}/import", files={"file": ("d.zip", zip_files(files), "application/zip")}
        )
        file_id = filed.json()["server_id"]
        out = await client.post(f"{SERVICES}/{file_id}/update", json={})
        assert out.status_code == 422 and out.json()["detail"]["code"] == "update_source_missing"

        # A version this CollHive cannot run, a missing one, and a tampered one.
        source_fixture.add_version(
            bump(fixture_files("smb_share_py"), "2.0.0"),
            requires={"definition_schema": 1, "context_api": 99},
        )
        source_fixture.add_version(
            bump(fixture_files("smb_share_py"), "1.0.9", _code="x = 1\n"),
            listed_hashes={"service.py": "0" * 64},
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        for version, code in (
            ("2.0.0", "version_unavailable"),
            ("5.5.5", "catalog_entry_not_found"),
            ("1.0.9", "file_hash_mismatch"),
        ):
            refused = await client.post(f"{SERVICES}/{server_id}/update", json={"version": version})
            assert refused.status_code == 422, version
            assert refused.json()["detail"]["code"] == code
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert got["imported_from"]["action"] == "import"  # nothing was applied


async def test_a_definition_with_another_runtime_is_refused(db, admin, source_fixture):
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        node = bump(
            fixture_files("smb_share_py"), "1.1.0", runtime="node", entry="service.mjs",
            pip_packages=[], _code="export {}\n",
        )  # fmt: skip
        node["service.mjs"] = node.pop("service.py", b"export {}\n")
        source_fixture.add_version(node)
        await client.post(f"{SOURCES}/{sid}/refresh")
        out = await client.post(f"{SERVICES}/{server_id}/update", json={})
    assert out.status_code == 422 and out.json()["detail"]["code"] == "runtime_changed"


async def test_workspace_preview_and_apply_is_one_audited_patch(db, admin, audit, source_fixture):
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document["pip_packages"] = ["requests>=2,<3", "pyyaml>=6"]
    document["max_instances"] = 5
    document["tools"][0]["timeout_seconds"] = 45
    document["tools"].append(
        {
            "name": "count_lines",
            "description": "Counts lines.",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            "argv_template": ["wc", "-l", "{path}"],
            "timeout_seconds": 30,
            "read_only": True,
        }
    )
    v11 = bump(text_tools, "1.1.0", **{k: v for k, v in document.items() if k != "version"})
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        used = await client.post(
            f"{DEFS}/catalog/use",
            json={
                "source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                "version": "1.0.0", "display_name": "Text",
            },
        )  # fmt: skip
        env_id = used.json()["server_id"]
        source_fixture.add_version(v11)
        await client.post(f"{SOURCES}/{sid}/refresh")
        before = (await client.get(f"{ENVS}/{env_id}")).json()
        assert before["update_available"]["version"] == "1.1.0"

        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        assert shown["code_diff"] is None and shown["setting_changes"] == []
        assert [c["field"] for c in shown["package_changes"]] == ["pip_packages"]
        fields = {c["field"] for c in shown["workspace_changes"]}
        assert fields == {"max_instances", "tools.count_words", "tools.count_lines"}
        added = next(c for c in shown["workspace_changes"] if c["field"] == "tools.count_lines")
        assert added["before"] == "(none)" and "wc" in added["after"]
        assert (await client.get(f"{ENVS}/{env_id}")).json()["max_instances"] == 3  # unchanged

        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.status_code == 200, out.text
        got = (await client.get(f"{ENVS}/{env_id}")).json()

    assert out.json()["kind"] == "workspace" and out.json()["version"] == "1.1.0"
    assert got["pip_packages"] == ["requests>=2,<3", "pyyaml>=6"]
    assert got["max_instances"] == 5
    assert [t["name"] for t in got["tools"]] == ["count_words", "count_matches", "count_lines"]
    assert got["tools"][0]["timeout_seconds"] == 45
    assert got["enabled"] is False and got["display_name"] == "Text"  # the PATCH keeps both
    assert got["latest_build"]["status"] == "queued"  # the image changed: a build was queued
    assert got["update_available"] is None
    origin = got["imported_from"]
    assert (origin["action"], origin["definition_version"], origin["source_id"]) == (
        "update",
        "1.1.0",
        sid,
    )
    # Audited as any update is, and as a definition update (no source text).
    assert len(audit.of(AdminActionType.EXECUTION_ENVIRONMENT_UPDATED)) == 1
    (event,) = audit.of(AdminActionType.DEFINITION_UPDATED)
    assert (event.kind, event.server_id, event.to_version) == ("workspace", env_id, "1.1.0")
    assert event.from_version == "1.0.0" and event.source_id == sid
    rows = (await db.execute(select(func.count()).select_from(DefinitionImport))).scalar_one()
    assert rows == 2


async def test_a_workspace_update_that_fails_validation_writes_nothing(db, admin, source_fixture):
    text_tools = fixture_files("text_tools")
    bad = yaml.safe_load(text_tools["definition.yaml"])
    bad["tools"][0]["argv_template"] = ["wc", "{nowhere}"]
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        used = await client.post(
            f"{DEFS}/catalog/use",
            json={"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                  "version": "1.0.0"},
        )  # fmt: skip
        env_id = used.json()["server_id"]
        source_fixture.add_version(bump(text_tools, "1.1.0", tools=bad["tools"]))
        await client.post(f"{SOURCES}/{sid}/refresh")
        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.status_code == 422, out.text
        got = (await client.get(f"{ENVS}/{env_id}")).json()
    assert got["imported_from"]["action"] == "import" and len(got["tools"]) == 2


async def test_a_stdio_mcp_service_updates_as_an_unpublished_draft_with_a_new_image(
    db, admin, source_fixture
):
    """The package is a line of the launch spec, so the update's code diff shows
    it, the package lists show no spurious change, and the new version needs a new image."""
    from backend.tests.fixtures.definitions import STDIO_FIXTURES

    (name,) = STDIO_FIXTURES
    files = fixture_files(name)
    source_fixture.add_version(files)
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        used = await client.post(
            f"{DEFS}/catalog/use",
            json={
                "source_id": sid,
                "kind": "service",
                "definition_id": "mcp-time",
                "version": "1.0.0",
            },
        )
        assert used.status_code == 201, used.text
        server_id = used.json()["server_id"]
        before = (await client.get(f"{SERVICES}/{server_id}")).json()

        newer = bump(
            files, "1.1.0", _code=files["launch.yaml"].decode().replace("2026.10.28", "2026.11.1")
        )
        source_fixture.add_version(newer)
        await client.post(f"{SOURCES}/{sid}/refresh")
        preview = await client.get(f"{SERVICES}/{server_id}/update-preview")
        assert preview.status_code == 200, preview.text
        shown = preview.json()
        assert shown["code_changed"] is True
        assert "2026.11.1" in shown["code_diff"]["text"]
        assert shown["package_changes"] == []

        applied = await client.post(f"{SERVICES}/{server_id}/update", json={})
        assert applied.status_code == 200, applied.text
        after = (await client.get(f"{SERVICES}/{server_id}")).json()
    assert after["pip_packages"] == ["mcp-server-time==2026.11.1"]
    assert after["image_hash"] != before["image_hash"]
    assert after["published_revision"] is None
    assert after["imported_from"]["definition_version"] == "1.1.0"


async def test_a_newer_version_with_more_threads_per_call_is_a_concurrency_group_change(
    db, admin, source_fixture
):
    """The threads per call are part of the concurrency group (shown, applied
    with it); a version that does not state them means 64."""
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        source_fixture.add_version(smb_v11(call_nproc=256))
        await client.post(f"{SOURCES}/{sid}/refresh")
        await client.post(f"{SERVICES}/{server_id}/update", json={})

        shown = (await client.get(f"{SERVICES}/{server_id}/update-preview?version=1.1.0")).json()
        concurrency = next(c for c in shown["setting_changes"] if c["field"] == "concurrency")
        assert concurrency["label"] == "Concurrent calls, memory and threads"
        assert "threads per call" not in concurrency["before"]
        assert concurrency["after"].endswith("256 threads per call")

        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["concurrency"]},
        )
        assert applied.status_code == 200, applied.text
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
    assert got["call_nproc"] == 256


async def test_a_newer_version_that_reaches_any_public_website_is_a_network_group_the_guard_gates(
    db, admin, source_fixture
):
    """The network group shows the mode; a record that still has an auth mode is
    refused the switch (the credential guard) until its Sign-in group is applied first."""
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        server_id = await _import_service(client, sid)
        source_fixture.add_version(
            smb_v11(
                network_access="public_web",
                network_allowlist=[],
                auth_type="none",
                secrets=[],
            )
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        await client.post(f"{SERVICES}/{server_id}/update", json={})

        shown = (await client.get(f"{SERVICES}/{server_id}/update-preview?version=1.1.0")).json()
        network = next(c for c in shown["setting_changes"] if c["field"] == "network_allowlist")
        assert network["label"] == "Network access"
        assert network["before"] == "files.example.com:445"
        assert network["after"] == "any public website"

        refused = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["network_allowlist"]},
        )
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "public_web_with_credential"
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert (got["network_access"], got["network_allowlist"]) == (
            "allowlist",
            ["files.example.com:445"],
        )

        applied = await client.post(
            f"{SERVICES}/{server_id}/update/settings",
            json={"version": "1.1.0", "fields": ["auth", "network_allowlist"]},
        )
        assert applied.status_code == 200, applied.text
        got = (await client.get(f"{SERVICES}/{server_id}")).json()
        assert (got["network_access"], got["network_allowlist"], got["auth_type"]) == (
            "public_web",
            [],
            None,
        )


async def test_a_workspace_update_from_schema_1_keeps_the_admins_live_view(
    db, admin, source_fixture
):
    """A definition that predates the live view cannot state it: replacing the tools must not
    switch off what the admin turned on."""
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document["max_instances"] = 5
    v11 = bump(text_tools, "1.1.0", **{k: v for k, v in document.items() if k != "version"})
    async with client_for(make_app(admin)) as client:
        sid = await _source(client)
        used = await client.post(
            f"{DEFS}/catalog/use",
            json={"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                  "version": "1.0.0"},
        )  # fmt: skip
        env_id = used.json()["server_id"]
        stored = (await client.get(f"{ENVS}/{env_id}")).json()
        tools = [
            {
                k: t[k]
                for k in (
                    "name",
                    "description",
                    "input_schema",
                    "argv_template",
                    "timeout_seconds",
                    "read_only",
                    "destructive",
                )
            }
            | {"live_view": t["name"] == "count_words"}
            for t in stored["tools"]
        ]
        patched = await client.patch(f"{ENVS}/{env_id}", json={"tools": tools})
        assert patched.status_code == 200, patched.text
        source_fixture.add_version(v11)
        await client.post(f"{SOURCES}/{sid}/refresh")
        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.status_code == 200, out.text
        got = (await client.get(f"{ENVS}/{env_id}")).json()
    assert got["max_instances"] == 5
    assert {t["name"]: t["live_view"] for t in got["tools"]} == {
        "count_words": True,
        "count_matches": False,
    }
