"""Definitions carry pinned build-time files: a workspace's optional ``files``,
exported only when there are some (so a definition without files still imports into an older
CollHive), checked like the environment's own create (the same refusals, in definition terms),
shown in the preview's needs, round-tripped through export and import, and compared by an
update (added, removed, changed; a new hash reads "new version") and applied as one audited
PATCH."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
import yaml

from backend.db.constants import AdminActionType
from backend.schemas.definitions import WorkspaceDefinition, definition_json
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    ENVS,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.fixtures.definitions_source import BASE_URL, bump

pytestmark = pytest.mark.asyncio

SHA_A = "a" * 64
SHA_B = "b" * 64
BLENDER = {
    "url": "https://download.blender.org/release/Blender4.5/blender-4.5.0-linux-x64.tar.xz",
    "sha256": SHA_A,
    "path": "/opt/blender",
    "unpack": True,
    "strip_components": 0,
}
FONT = {
    "url": "https://fonts.example.com/Inter.ttf",
    "sha256": SHA_B,
    "path": "/usr/local/share/fonts/Inter.ttf",
    "unpack": False,
    "strip_components": 0,
}


def _workspace(**changes) -> bytes:
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(changes)
    return zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})


async def _post(client, route: str, data: bytes, **fields):
    return await client.post(
        f"{DEFS}/{route}",
        files={"file": ("definition.zip", data, "application/zip")},
        data=fields,
    )


def _definition_of(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def test_a_definition_without_files_exports_no_files_key_and_the_schema_names_the_field(
    db, admin
):
    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    assert "files" not in definition_json(WorkspaceDefinition.model_validate(document))
    with_files = definition_json(
        WorkspaceDefinition.model_validate({**document, "files": [BLENDER]})
    )
    assert with_files["files"] == [BLENDER]
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    props = schema["$defs"]["WorkspaceDefinition"]["properties"]
    assert props["files"]["default"] == []
    assert props["files"]["maxItems"] == 32
    assert set(schema["$defs"]["EnvironmentFile"]["properties"]) == {
        "url",
        "sha256",
        "path",
        "unpack",
        "strip_components",
    }
    # A service has them too (context API 3), with the same entry shape and cap.
    service = schema["$defs"]["ServiceDefinition"]["properties"]["files"]
    assert service["default"] == [] and service["maxItems"] == 32


async def test_a_service_definition_with_files_needs_context_api_3(db, admin):
    document = yaml.safe_load(fixture_files("smb_share_py")["definition.yaml"])

    def zipped(context_api: int) -> bytes:
        return zip_files(
            {
                **fixture_files("smb_share_py"),
                "definition.yaml": yaml.safe_dump(
                    {
                        **document,
                        "requires": {**document["requires"], "context_api": context_api},
                        "files": [BLENDER],
                    }
                ).encode(),
            }
        )

    async with client_for(make_app(admin)) as client:
        refused = await _post(client, "preview", zipped(2))
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["field"] == "requires.context_api"
        accepted = await _post(client, "preview", zipped(3))
        assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize(
    ("files", "code", "field"),
    [
        (
            [{**BLENDER, "url": "http://download.blender.org/a.tar.xz"}],
            "file_url_invalid",
            "files[0].url",
        ),
        ([BLENDER, {**FONT, "sha256": "xyz"}], "file_sha256_invalid", "files[1].sha256"),
        ([{**BLENDER, "path": "/opt/collhive/x"}], "file_path_invalid", "files[0].path"),
        ([BLENDER, {**FONT, "path": "/opt/blender"}], "file_path_duplicate", "files[1].path"),
        (
            [{**FONT, "path": f"/opt/f{i}"} for i in range(33)],
            None,  # more than the schema's own cap of 32: a plain 422
            None,
        ),
    ],
)
async def test_a_refused_file_fails_the_preview_and_the_import_alike(db, admin, files, code, field):
    async with client_for(make_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await _post(client, route, _workspace(files=files), display_name="Text")
            assert refused.status_code == 422, refused.text
            if code is not None:
                detail = refused.json()["detail"]
                assert (detail["code"], detail["field"]) == (code, field)
        assert (await client.get(ENVS)).json() == []


async def test_an_unknown_key_in_a_file_is_refused(db, admin):
    async with client_for(make_app(admin)) as client:
        refused = await _post(client, "preview", _workspace(files=[{**FONT, "mode": "0777"}]))
    assert refused.status_code == 422, refused.text


async def test_the_preview_lists_the_files_a_definition_downloads(db, admin):
    async with client_for(make_app(admin)) as client:
        shown = await _post(client, "preview", _workspace(files=[BLENDER, FONT]))
        assert shown.status_code == 200, shown.text
        needs = shown.json()["needs"]
        assert needs["files"] == [BLENDER, FONT]
        plain = (await _post(client, "preview", _workspace())).json()["needs"]
        assert plain["files"] == []


async def test_files_round_trip_through_import_and_export(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        imported = await _post(
            client, "import", _workspace(files=[BLENDER, FONT]), display_name="Blender"
        )
        assert imported.status_code == 201, imported.text
        env_id = imported.json()["server_id"]
        got = (await client.get(f"{ENVS}/{env_id}")).json()
        assert got["files"] == [BLENDER, FONT]
        assert got["latest_build"]["status"] == "queued"
        exported = await client.get(f"{ENVS}/{env_id}/export")
        assert _definition_of(exported.content)["files"] == [BLENDER, FONT]
        again = await _post(client, "import", exported.content, display_name="Copy")
        assert again.status_code == 201, again.text
        copy = (await client.get(f"{ENVS}/{again.json()['server_id']}")).json()
        assert copy["files"] == [BLENDER, FONT]
        assert copy["image_hash"] == got["image_hash"]
        # A record with no files exports no key.
        plain = await _post(client, "import", _workspace(), display_name="Plain")
        exported_plain = await client.get(f"{ENVS}/{plain.json()['server_id']}/export")
        assert "files" not in _definition_of(exported_plain.content)


async def test_an_update_lists_added_removed_and_changed_files_and_applies_them(
    db, admin, audit, source_fixture
):
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document.pop("version")
    async with client_for(make_app(admin)) as client:
        sid = (
            await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
        ).json()["id"]
        await client.post(f"{SOURCES}/{sid}/refresh")
        use = {
            "source_id": sid,
            "kind": "workspace",
            "definition_id": "text-tools",
            "version": "1.0.0",
            "display_name": "Text",
        }
        env_id = (await client.post(f"{DEFS}/catalog/use", json=use)).json()["server_id"]
        assert (await client.get(f"{ENVS}/{env_id}")).json()["files"] == []

        # 1.1.0 adds two files.
        source_fixture.add_version(
            bump(text_tools, "1.1.0", **{**document, "files": [BLENDER, FONT]})
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        changes = {c["field"]: c for c in shown["package_changes"]}
        assert set(changes) == {"files./opt/blender", "files./usr/local/share/fonts/Inter.ttf"}
        added = changes["files./opt/blender"]
        assert added["before"] == "(none)"
        assert added["after"] == (
            "blender-4.5.0-linux-x64.tar.xz · download.blender.org · /opt/blender · unpacked"
        )
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        env = (await client.get(f"{ENVS}/{env_id}")).json()
        assert env["files"] == [BLENDER, FONT]
        assert env["latest_build"]["status"] == "queued"

        # 1.2.0: Blender gets a new hash, the font is gone.
        newer = {**BLENDER, "sha256": "c" * 64}
        source_fixture.add_version(bump(text_tools, "1.2.0", **{**document, "files": [newer]}))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        changes = {c["field"]: c for c in shown["package_changes"]}
        changed = changes["files./opt/blender"]
        assert changed["after"].endswith("(new version)")
        assert (
            "sha256 aaaaaaaaaaaa" in changed["before"] and "sha256 cccccccccccc" in changed["after"]
        )
        removed = changes["files./usr/local/share/fonts/Inter.ttf"]
        assert removed["before"].startswith("Inter.ttf · fonts.example.com")
        assert removed["after"] == "(none)"
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        assert (await client.get(f"{ENVS}/{env_id}")).json()["files"] == [newer]

        # 1.3.0 states no files: they go, like the packages a definition no longer lists.
        source_fixture.add_version(bump(text_tools, "1.3.0", **document))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        assert [c["field"] for c in shown["package_changes"]] == ["files./opt/blender"]
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        assert (await client.get(f"{ENVS}/{env_id}")).json()["files"] == []
    assert len(audit.of(AdminActionType.DEFINITION_UPDATED)) == 3


async def test_the_same_files_in_another_order_are_a_change(db, admin, audit, source_fixture):
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document.pop("version")
    other = {
        "url": "https://download.blender.org/release/other.tar.xz",
        "sha256": "d" * 64,
        "path": "/opt/other",
        "unpack": True,
        "strip_components": 0,
    }
    async with client_for(make_app(admin)) as client:
        sid = (
            await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
        ).json()["id"]
        await client.post(f"{SOURCES}/{sid}/refresh")
        use = {
            "source_id": sid,
            "kind": "workspace",
            "definition_id": "text-tools",
            "version": "1.0.0",
            "display_name": "Text",
        }
        env_id = (await client.post(f"{DEFS}/catalog/use", json=use)).json()["server_id"]
        source_fixture.add_version(
            bump(text_tools, "1.1.0", **{**document, "files": [BLENDER, other]})
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        source_fixture.add_version(
            bump(text_tools, "1.2.0", **{**document, "files": [other, BLENDER]})
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        changes = {c["field"]: c for c in shown["package_changes"]}
        assert set(changes) == {"files.order"}
        assert changes["files.order"]["after"].startswith("files reordered: /opt/other")
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        assert [f["path"] for f in (await client.get(f"{ENVS}/{env_id}")).json()["files"]] == [
            "/opt/other",
            "/opt/blender",
        ]
