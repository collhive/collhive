"""A workspace definition's ``network_allowlist``: needs definition schema 5 and internet access,
is a suggestion (an import sets it, an update keeps the admin's list and says when the definition's
differs), and an export writes the current list, only when there is one."""

from __future__ import annotations

import io
import zipfile

import pytest
import yaml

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

SITES = ["portal.example.com", "*.cdn.example.com"]


def _workspace(schema: int = 5, **changes) -> bytes:
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document["requires"] = {**document["requires"], "definition_schema": schema}
    document.update(changes)
    return zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})


async def _post(client, route: str, data: bytes, **fields):
    return await client.post(
        f"{DEFS}/{route}",
        files={"file": ("definition.zip", data, "application/zip")},
        data=fields,
    )


def _exported(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def test_the_list_needs_schema_5_internet_access_and_valid_entries(db, admin):
    async with client_for(make_app(admin)) as client:
        too_old = await _post(
            client, "preview", _workspace(4, internet_access=True, network_allowlist=SITES)
        )
        assert too_old.status_code == 422
        assert too_old.json()["detail"]["field"] == "requires.definition_schema"
        no_internet = await _post(client, "preview", _workspace(network_allowlist=SITES))
        assert no_internet.status_code == 422
        for entries in (["example.com:443"], ["203.0.113.5"], []):
            refused = await _post(
                client,
                "preview",
                _workspace(internet_access=True, network_allowlist=entries),
            )
            assert refused.status_code == 422, entries
        ok = await _post(
            client, "preview", _workspace(internet_access=True, network_allowlist=SITES)
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["needs"]["network_allowlist"] == SITES


async def test_an_import_sets_the_list_and_an_export_writes_it_back(db, admin):
    async with client_for(make_app(admin)) as client:
        imported = await _post(
            client,
            "import",
            _workspace(internet_access=True, network_allowlist=["Portal.Example.com"]),
            display_name="Sites",
        )
        assert imported.status_code == 201, imported.text
        env_id = imported.json()["server_id"]
        assert (await client.get(f"{ENVS}/{env_id}")).json()["network_allowlist"] == [
            "portal.example.com"
        ]
        document = _exported((await client.get(f"{ENVS}/{env_id}/export")).content)
        assert document["network_allowlist"] == ["portal.example.com"]
        assert document["requires"]["definition_schema"] == 5

        plain = await _post(client, "import", _workspace(1), display_name="Plain")
        plain_doc = _exported(
            (await client.get(f"{ENVS}/{plain.json()['server_id']}/export")).content
        )
        assert "network_allowlist" not in plain_doc
        assert plain_doc["requires"]["definition_schema"] != 5


async def test_an_update_keeps_the_admins_list_and_reports_a_different_suggestion(
    db, admin, source_fixture
):
    base = fixture_files("text_tools")
    document = yaml.safe_load(base["definition.yaml"])
    document.pop("version")
    document["requires"] = {**document["requires"], "definition_schema": 5}
    document["internet_access"] = True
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
        # The admin limits the workspace to their own list.
        patched = await client.patch(
            f"{ENVS}/{env_id}",
            json={"internet_access": True, "network_allowlist": ["mine.example.com"]},
        )
        assert patched.status_code == 200, patched.text

        # 1.1.0 suggests another list: the preview does not apply it, the update says so.
        source_fixture.add_version(bump(base, "1.1.0", **{**document, "network_allowlist": SITES}))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        assert shown["suggested_network_allowlist"] == SITES
        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.status_code == 200, out.text
        assert out.json()["suggested_network_allowlist"] == SITES
        assert (await client.get(f"{ENVS}/{env_id}")).json()["network_allowlist"] == [
            "mine.example.com"
        ]

        # 1.2.0 suggests the admin's own list: nothing differs, nothing is said.
        source_fixture.add_version(
            bump(base, "1.2.0", **{**document, "network_allowlist": ["mine.example.com"]})
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        assert shown["suggested_network_allowlist"] is None
        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.json()["suggested_network_allowlist"] is None
        assert (await client.get(f"{ENVS}/{env_id}")).json()["network_allowlist"] == [
            "mine.example.com"
        ]

        # 1.3.0 states no list: the admin's list stays.
        source_fixture.add_version(bump(base, "1.3.0", **document))
        await client.post(f"{SOURCES}/{sid}/refresh")
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        assert (await client.get(f"{ENVS}/{env_id}")).json()["network_allowlist"] == [
            "mine.example.com"
        ]


async def test_an_update_turning_internet_on_applies_the_list_and_turning_it_off_removes_it(
    db, admin, source_fixture
):
    base = fixture_files("text_tools")
    document = yaml.safe_load(base["definition.yaml"])
    document.pop("version")
    document["requires"] = {**document["requires"], "definition_schema": 5}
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
        got = (await client.get(f"{ENVS}/{env_id}")).json()
        assert got["internet_access"] is False and got["network_allowlist"] is None

        # 1.1.0 turns internet on, limited to one site: with no admin list to keep, it applies.
        source_fixture.add_version(
            bump(
                base,
                "1.1.0",
                **{**document, "internet_access": True, "network_allowlist": ["only.example.com"]},
            )
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        change = next(c for c in shown["workspace_changes"] if c["field"] == "network_allowlist")
        assert (change["before"], change["after"]) == ("(none)", "only.example.com")
        assert shown["suggested_network_allowlist"] is None
        out = await client.post(f"{ENVS}/{env_id}/update", json={})
        assert out.status_code == 200, out.text
        assert out.json()["suggested_network_allowlist"] is None
        got = (await client.get(f"{ENVS}/{env_id}")).json()
        assert got["internet_access"] is True
        assert got["network_allowlist"] == ["only.example.com"]

        # 1.2.0 turns internet off: the list goes with it, and the preview says so.
        source_fixture.add_version(bump(base, "1.2.0", **{**document, "internet_access": False}))
        await client.post(f"{SOURCES}/{sid}/refresh")
        shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
        change = next(c for c in shown["workspace_changes"] if c["field"] == "network_allowlist")
        assert change["before"] == "only.example.com"
        assert change["after"] == "removed (internet access is off)"
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        got = (await client.get(f"{ENVS}/{env_id}")).json()
        assert got["internet_access"] is False and got["network_allowlist"] is None

        # 1.3.0 turns internet on with no list: the whole public web.
        source_fixture.add_version(bump(base, "1.3.0", **{**document, "internet_access": True}))
        await client.post(f"{SOURCES}/{sid}/refresh")
        assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
        got = (await client.get(f"{ENVS}/{env_id}")).json()
        assert got["internet_access"] is True and got["network_allowlist"] is None


SECRET_TOOL = {
    "name": "sign_in",
    "description": "Sign in with the typed password",
    "input_schema": {
        "type": "object",
        "properties": {"password": {"type": "string", "x-collhive-secret": True}},
        "required": ["password"],
    },
    "argv_template": ["sh", "-c", "cat > /dev/null"],
}


@pytest.mark.parametrize("sites", [None, ["portal.example.com"]])
async def test_a_workspace_with_a_secret_tool_exports_schema_6_and_round_trips(db, admin, sites):
    extra = {"internet_access": True, "network_allowlist": sites} if sites else {}
    async with client_for(make_app(admin)) as client:
        files = fixture_files("text_tools")
        document = yaml.safe_load(files["definition.yaml"])
        document["requires"] = {**document["requires"], "definition_schema": 6}
        document["exec_tool_enabled"] = False
        document["tools"] = [SECRET_TOOL]
        document.update(extra)
        data = zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})
        imported = await _post(client, "import", data, display_name="Secret")
        assert imported.status_code == 201, imported.text
        env_id = imported.json()["server_id"]

        exported = (await client.get(f"{ENVS}/{env_id}/export")).content
        out = _exported(exported)
        assert out["requires"]["definition_schema"] == 6  # the secret rule outranks the list's 5
        assert out.get("network_allowlist") == sites
        assert out["tools"][0]["input_schema"]["properties"]["password"]["x-collhive-secret"]

        # What was exported imports again, to an identical workspace.
        again = await _post(client, "import", exported, display_name="Secret again")
        assert again.status_code == 201, again.text
        second = _exported((await client.get(f"{ENVS}/{again.json()['server_id']}/export")).content)
        assert second["tools"] == out["tools"]
        assert second.get("network_allowlist") == sites
        assert second["requires"]["definition_schema"] == 6
