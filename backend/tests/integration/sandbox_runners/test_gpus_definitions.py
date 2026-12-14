"""Definitions carry a GPU: a workspace's optional ``gpu``, exported only when it is
not ``none`` (so a GPU-free definition still imports into an older CollHive), shown in the preview's
needs, checked against the runner chosen on import - or the default's - and refused with the reason,
and applied by an update only when the new version asks for one."""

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
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.sandbox_runners.test_gpus import MI210, _gpu_runner
from backend.tests.integration.sandbox_runners.test_health import HealthFake

pytestmark = pytest.mark.asyncio


def _workspace(**changes) -> bytes:
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(changes)
    return zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})


def _post_args(data: bytes, **fields) -> dict:
    return {
        "files": {"file": ("definition.zip", data, "application/zip")},
        "data": fields,
    }


async def _post(client, route: str, data: bytes, **fields):
    prepared = _post_args(data, **fields)
    return await client.post(f"{DEFS}/{route}", files=prepared["files"], data=prepared["data"])


def _definition_of(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def test_a_gpu_free_definition_exports_no_gpu_key_and_the_schema_names_the_field(db, admin):
    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    assert "gpu" not in definition_json(WorkspaceDefinition.model_validate(document))
    asked = definition_json(WorkspaceDefinition.model_validate({**document, "gpu": "nvidia"}))
    assert asked["gpu"] == "nvidia"
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    props = schema["$defs"]["WorkspaceDefinition"]["properties"]
    assert props["gpu"]["default"] == "none"
    assert schema["$defs"]["EnvironmentGpu"]["enum"] == ["none", "any", "nvidia", "amd", "intel"]
    # A service has no GPU.
    assert "gpu" not in schema["$defs"]["ServiceDefinition"]["properties"]


async def test_a_definition_with_an_unknown_gpu_is_refused(db, admin):
    async with client_for(make_app(admin)) as client:
        refused = await _post(client, "preview", _workspace(gpu="matrox"))
    assert refused.status_code == 422, refused.text


async def test_the_preview_shows_the_gpu_a_definition_asks_for(db, admin):
    async with client_for(make_app(admin)) as client:
        for kind in ("any", "nvidia", "amd", "intel"):
            needs = (await _post(client, "preview", _workspace(gpu=kind))).json()["needs"]
            assert needs["gpu"] == kind
        plain = (await _post(client, "preview", _workspace())).json()["needs"]
        assert plain["gpu"] == "none"


async def test_an_import_onto_a_runner_that_cannot_give_the_gpu_is_refused_with_the_reason(
    db, admin
):
    with RunnerWorld(db) as world:
        await world.add("Shared", HealthFake())  # the default, not dedicated
        _fake, dedicated = await _gpu_runner(db, world, "Render box")
        _fake, amd_box = await _gpu_runner(db, world, "AMD box", gpus=(MI210,))
        async with client_for(make_app(admin)) as client:
            # No runner named: the default's flag applies.
            default = await _post(client, "import", _workspace(gpu="nvidia"), display_name="Text")
            assert default.status_code == 422, default.text
            detail = default.json()["detail"]
            assert detail["code"] == "runner_not_dedicated" and detail["field"] == "gpu"
            assert detail["message"].startswith("«Shared» is not dedicated to GPU sandboxes.")
            # A dedicated runner without that vendor.
            wrong = await _post(
                client,
                "import",
                _workspace(gpu="nvidia"),
                runner_id=str(amd_box.id),
                display_name="Text",
            )
            assert wrong.status_code == 422
            assert wrong.json()["detail"]["message"].startswith("«AMD box» reports no NVIDIA GPU.")
            # Intel is judged like every vendor: this runner reports none.
            no_intel = await _post(
                client,
                "import",
                _workspace(gpu="intel"),
                runner_id=str(dedicated.id),
                display_name="Text",
            )
            assert no_intel.status_code == 422
            assert no_intel.json()["detail"]["message"].startswith(
                "«Render box» reports no Intel GPU."
            )
            # The admin picks one that can, and it goes through; its GPU round-trips.
            ok = await _post(
                client,
                "import",
                _workspace(gpu="nvidia"),
                runner_id=str(dedicated.id),
                display_name="Text",
            )
            assert ok.status_code == 201, ok.text
            env_id = ok.json()["server_id"]
            got = (await client.get(f"{ENVS}/{env_id}")).json()
            assert got["gpu"] == "nvidia" and got["runner_id"] == str(dedicated.id)
            exported = _definition_of((await client.get(f"{ENVS}/{env_id}/export")).content)
            assert exported["gpu"] == "nvidia"
            # Nothing was created by the refusals.
            names = [e["display_name"] for e in (await client.get(ENVS)).json()]
            assert names == ["Text"]
            # A record asking for no GPU exports no key, wherever it runs.
            plain = await _post(
                client, "import", _workspace(), runner_id=str(dedicated.id), display_name="Plain"
            )
            exported_plain = await client.get(f"{ENVS}/{plain.json()['server_id']}/export")
            assert "gpu" not in _definition_of(exported_plain.content)


async def test_start_from_a_catalogue_definition_asking_for_a_gpu_takes_a_runner(
    db, admin, source_fixture
):
    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    document.pop("version")
    source_fixture.add_version(
        bump(fixture_files("text_tools"), "1.1.0", **{**document, "gpu": "any"})
    )
    with RunnerWorld(db) as world:
        await world.add("Shared", HealthFake())
        _fake, dedicated = await _gpu_runner(db, world, "Render box")
        async with client_for(make_app(admin)) as client:
            sid = (
                await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
            ).json()["id"]
            await client.post(f"{SOURCES}/{sid}/refresh")
            use = {"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                   "version": "1.1.0", "display_name": "Text"}  # fmt: skip
            refused = await client.post(f"{DEFS}/catalog/use", json=use)
            assert refused.status_code == 422, refused.text
            assert "not dedicated" in refused.json()["detail"]["message"]
            ok = await client.post(
                f"{DEFS}/catalog/use", json={**use, "runner_id": str(dedicated.id)}
            )
            assert ok.status_code == 201, ok.text
            assert (await client.get(f"{ENVS}/{ok.json()['server_id']}")).json()["gpu"] == "any"


async def test_an_update_applies_a_stated_gpu_only_and_a_refused_one_writes_nothing(
    db, admin, audit, source_fixture
):
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document.pop("version")
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        async with client_for(make_app(admin)) as client:
            sid = (
                await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
            ).json()["id"]
            await client.post(f"{SOURCES}/{sid}/refresh")
            use = {"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                   "version": "1.0.0", "display_name": "Text",
                   "runner_id": str(row.id)}  # fmt: skip
            env_id = (await client.post(f"{DEFS}/catalog/use", json=use)).json()["server_id"]
            # The admin asks for a GPU by hand; a definition that states none must not wipe it.
            assert (
                await client.patch(f"{ENVS}/{env_id}", json={"gpu": "nvidia"})
            ).status_code == 200

            source_fixture.add_version(
                bump(text_tools, "1.1.0", **{**document, "max_instances": 5})
            )
            await client.post(f"{SOURCES}/{sid}/refresh")
            assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
            assert (await client.get(f"{ENVS}/{env_id}")).json()["gpu"] == "nvidia"

            # A version that asks for another GPU shows it in the review and applies it.
            source_fixture.add_version(bump(text_tools, "1.2.0", **{**document, "gpu": "any"}))
            await client.post(f"{SOURCES}/{sid}/refresh")
            shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
            changes = {c["field"]: (c["before"], c["after"]) for c in shown["workspace_changes"]}
            assert changes["gpu"] == ("nvidia", "any")
            assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
            assert (await client.get(f"{ENVS}/{env_id}")).json()["gpu"] == "any"

            # A version asking for a vendor the runner lacks is refused; nothing is written.
            source_fixture.add_version(bump(text_tools, "1.3.0", **{**document, "gpu": "amd"}))
            await client.post(f"{SOURCES}/{sid}/refresh")
            refused = await client.post(f"{ENVS}/{env_id}/update", json={})
            assert refused.status_code == 422, refused.text
            assert "reports no AMD GPU" in refused.json()["detail"]["message"]
            assert (await client.get(f"{ENVS}/{env_id}")).json()["gpu"] == "any"
    assert len(audit.of(AdminActionType.DEFINITION_UPDATED)) == 2
