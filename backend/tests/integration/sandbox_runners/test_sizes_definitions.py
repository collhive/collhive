"""Definitions carry a sandbox size: a workspace's CPUs, memory and work
space and a service's CPUs, optional and exported only when set (so a size-free definition still
imports into an older CollHive), shown in the preview, checked against the runner chosen on import -
or the default's - and refused with the numbers, and applied by an update only when the new version
states them."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
import yaml
from backend.db.constants import AdminActionType
from backend.schemas.definitions import ServiceDefinition, WorkspaceDefinition, definition_json
from backend.tests.fixtures.definition_source_app import (
    DEFS,
    ENVS,
    SERVICES,
    SOURCES,
    client_for,
    make_app,
)
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.fixtures.definitions_source import BASE_URL, bump
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.sandbox_runners.test_health import HealthFake

pytestmark = pytest.mark.asyncio

BIG = {"max_cpus": 8, "max_memory_mib": 16384, "max_work_mib": 4096}


def _workspace(**changes) -> bytes:
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(changes)
    return zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})


def _service(**changes) -> bytes:
    files = fixture_files("smb_share_py")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(changes)
    return zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})


def _upload(data: bytes, **fields) -> dict:
    return {"files": {"file": ("definition.zip", data, "application/zip")}, "data": fields}


async def _post(client, route: str, data: bytes, **fields):
    prepared = _upload(data, **fields)
    return await client.post(f"{DEFS}/{route}", files=prepared["files"], data=prepared["data"])


def _definition_of(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def test_a_size_free_definition_exports_no_size_key_and_the_schema_names_the_fields(
    db, admin
):
    body = definition_json(
        WorkspaceDefinition.model_validate(
            yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
        )
    )
    assert not {"cpus", "memory_mib", "work_mib"} & body.keys()
    stated = definition_json(
        WorkspaceDefinition.model_validate(
            {
                **yaml.safe_load(fixture_files("text_tools")["definition.yaml"]),
                "cpus": 4,
                "memory_mib": 8192,
                "work_mib": 2048,
            }
        )
    )
    assert (stated["cpus"], stated["memory_mib"], stated["work_mib"]) == (4, 8192, 2048)
    service = definition_json(
        ServiceDefinition.model_validate(
            {**yaml.safe_load(fixture_files("smb_share_py")["definition.yaml"]), "cpus": 3}
        )
    )
    assert service["cpus"] == 3
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    workspace_props = schema["$defs"]["WorkspaceDefinition"]["properties"]
    service_props = schema["$defs"]["ServiceDefinition"]["properties"]
    assert {"cpus", "memory_mib", "work_mib"} <= workspace_props.keys()
    assert "cpus" in service_props


async def test_the_preview_shows_the_size_a_definition_asks_for(db, admin):
    async with client_for(make_app(admin)) as client:
        asked = await _post(client, "preview", _workspace(cpus=4, memory_mib=8192, work_mib=4096))
        assert asked.status_code == 200, asked.text
        needs = asked.json()["needs"]
        assert (needs["cpus"], needs["memory_mib"], needs["work_mib"]) == (4, 8192, 4096)
        plain = (await _post(client, "preview", _workspace())).json()["needs"]
        assert plain["cpus"] is None and plain["work_mib"] is None
        service = (await _post(client, "preview", _service(cpus=2))).json()["needs"]
        assert service["cpus"] == 2 and service["memory_mib"] == 2048  # its memory is always stated


async def test_an_import_onto_a_runner_that_fits_keeps_the_size_and_an_export_round_trips(
    db, admin
):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        await world.add("Big", HealthFake(), **BIG)
        async with client_for(make_app(admin)) as client:
            made = await _post(
                client,
                "import",
                _workspace(cpus=4, memory_mib=8192, work_mib=2048),
                runner_id=str(world.id_of("Big")),
                display_name="Text on Big",
            )
            assert made.status_code == 201, made.text
            env_id = made.json()["server_id"]
            got = (await client.get(f"{ENVS}/{env_id}")).json()
            assert (got["cpus"], got["memory_mib"], got["work_mib"]) == (4, 8192, 2048)
            assert got["runner_id"] == str(world.id_of("Big"))
            exported = await client.get(f"{ENVS}/{env_id}/export")
            document = _definition_of(exported.content)
            assert (document["cpus"], document["memory_mib"], document["work_mib"]) == (
                4,
                8192,
                2048,
            )
            service = await _post(
                client,
                "import",
                _service(cpus=3),
                runner_id=str(world.id_of("Big")),
                display_name="Shares on Big",
            )
            assert service.status_code == 201, service.text
            sid = service.json()["server_id"]
            assert (await client.get(f"{SERVICES}/{sid}")).json()["cpus"] == 3
            assert (
                _definition_of((await client.get(f"{SERVICES}/{sid}/export")).content)["cpus"] == 3
            )
            # A record on the runner's default exports no size.
            plain = await _post(client, "import", _workspace(), runner_id=str(world.id_of("Big")))
            exported_plain = await client.get(f"{ENVS}/{plain.json()['server_id']}/export")
            assert (
                not {"cpus", "memory_mib", "work_mib"}
                & _definition_of(exported_plain.content).keys()
            )


async def test_an_import_onto_a_runner_that_is_too_small_is_refused_with_the_numbers(db, admin):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())  # the default: today's size
        await world.add("Big", HealthFake(), **BIG)
        async with client_for(make_app(admin)) as client:
            # No runner named: the default's maximum applies.
            refused = await _post(client, "import", _workspace(cpus=4), display_name="Text")
            assert refused.status_code == 422, refused.text
            detail = refused.json()["detail"]
            assert detail["code"] == "size_exceeds_runner" and detail["field"] == "cpus"
            assert detail["message"] == (
                "«Text» asks for 4 CPUs; "
                "the «Alpha» sandbox runner allows at most 1 CPU per sandbox. "
                "Raise the runner's maximum in System → Sandbox runners, or choose a larger runner."
            )
            assert detail["runner_id"] == str(world.id_of("Alpha"))
            small = await _post(
                client, "import", _service(cpus=4), runner_id=str(world.id_of("Alpha"))
            )
            assert small.status_code == 422 and "asks for 4 CPUs" in small.text
            # The admin picks a bigger runner and it goes through.
            ok = await _post(
                client,
                "import",
                _workspace(cpus=4),
                runner_id=str(world.id_of("Big")),
                display_name="Text",
            )
            assert ok.status_code == 201, ok.text
            # Nothing was created by the refusals.
            names = [e["display_name"] for e in (await client.get(ENVS)).json()]
            assert names == ["Text"]


async def test_a_runner_that_does_not_exist_is_refused_on_import(db, admin):
    async with client_for(make_app(admin)) as client:
        gone = await _post(
            client, "import", _workspace(), runner_id="00000000-0000-0000-0000-000000000000"
        )
        assert gone.status_code == 422
        assert gone.json()["detail"]["code"] == "runner_not_found"
        bad = await _post(client, "import", _workspace(), runner_id="not-a-uuid")
        assert bad.status_code == 422 and bad.json()["detail"]["field"] == "runner_id"


async def test_start_from_a_catalogue_definition_takes_a_runner_too(db, admin, source_fixture):
    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    document.pop("version")
    sized = bump(fixture_files("text_tools"), "1.1.0", **{**document, "cpus": 4})
    source_fixture.add_version(sized)
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        await world.add("Big", HealthFake(), **BIG)
        async with client_for(make_app(admin)) as client:
            created = await client.post(
                SOURCES, json={"display_name": "Acme", "base_url": BASE_URL}
            )
            sid = created.json()["id"]
            await client.post(f"{SOURCES}/{sid}/refresh")
            use = {"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                   "version": "1.1.0", "display_name": "Text"}  # fmt: skip
            refused = await client.post(f"{DEFS}/catalog/use", json=use)
            assert refused.status_code == 422, refused.text
            assert "asks for 4 CPUs" in refused.json()["detail"]["message"]
            ok = await client.post(
                f"{DEFS}/catalog/use", json={**use, "runner_id": str(world.id_of("Big"))}
            )
            assert ok.status_code == 201, ok.text
            got = (await client.get(f"{ENVS}/{ok.json()['server_id']}")).json()
    assert got["cpus"] == 4 and got["runner"]["display_name"] == "Big"


async def test_an_update_applies_a_stated_size_only_and_a_refused_one_writes_nothing(
    db, admin, audit, source_fixture
):
    text_tools = fixture_files("text_tools")
    document = yaml.safe_load(text_tools["definition.yaml"])
    document.pop("version")
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), **BIG)
        async with client_for(make_app(admin)) as client:
            sid = (
                await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
            ).json()["id"]
            await client.post(f"{SOURCES}/{sid}/refresh")
            use = {"source_id": sid, "kind": "workspace", "definition_id": "text-tools",
                   "version": "1.0.0", "display_name": "Text"}  # fmt: skip
            env_id = (await client.post(f"{DEFS}/catalog/use", json=use)).json()["server_id"]
            # The admin sets a size by hand; a definition that states none must not wipe it.
            await client.patch(f"{ENVS}/{env_id}", json={"cpus": 2})

            source_fixture.add_version(
                bump(text_tools, "1.1.0", **{**document, "max_instances": 5})
            )
            await client.post(f"{SOURCES}/{sid}/refresh")
            assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
            assert (await client.get(f"{ENVS}/{env_id}")).json()["cpus"] == 2

            # A version that states a size shows it in the review and applies it.
            source_fixture.add_version(
                bump(text_tools, "1.2.0", **{**document, "cpus": 4, "memory_mib": 8192})
            )
            await client.post(f"{SOURCES}/{sid}/refresh")
            shown = (await client.get(f"{ENVS}/{env_id}/update-preview")).json()
            changes = {c["field"]: (c["before"], c["after"]) for c in shown["workspace_changes"]}
            assert changes["cpus"] == ("2", "4") and changes["memory_mib"] == ("(none)", "8192")
            assert (await client.post(f"{ENVS}/{env_id}/update", json={})).status_code == 200
            got = (await client.get(f"{ENVS}/{env_id}")).json()
            assert (got["cpus"], got["memory_mib"]) == (4, 8192)

            # A version asking for more than the runner allows is refused; nothing is written.
            source_fixture.add_version(bump(text_tools, "1.3.0", **{**document, "cpus": 16}))
            await client.post(f"{SOURCES}/{sid}/refresh")
            refused = await client.post(f"{ENVS}/{env_id}/update", json={})
            assert refused.status_code == 422, refused.text
            assert "asks for 16 CPUs" in refused.json()["detail"]["message"]
            assert (await client.get(f"{ENVS}/{env_id}")).json()["cpus"] == 4
    assert len(audit.of(AdminActionType.DEFINITION_UPDATED)) == 2


async def test_a_service_update_offers_the_cpus_with_the_concurrency_group(
    db, admin, audit, source_fixture
):
    from backend.tests.integration.definition_sources.test_updates import smb_v11

    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), **BIG)
        async with client_for(make_app(admin)) as client:
            sid = (
                await client.post(SOURCES, json={"display_name": "Acme", "base_url": BASE_URL})
            ).json()["id"]
            await client.post(f"{SOURCES}/{sid}/refresh")
            used = await client.post(
                f"{DEFS}/catalog/use",
                json={"source_id": sid, "kind": "service", "definition_id": "smb-share",
                      "version": "1.0.0", "display_name": "Shares"},
            )  # fmt: skip
            service_id = used.json()["server_id"]
            source_fixture.add_version(smb_v11(cpus=4))
            await client.post(f"{SOURCES}/{sid}/refresh")
            shown = (await client.get(f"{SERVICES}/{service_id}/update-preview")).json()
            group = next(c for c in shown["setting_changes"] if c["field"] == "concurrency")
            assert "4 CPUs" in group["after"] and "CPU" not in group["before"]
            applied = await client.post(
                f"{SERVICES}/{service_id}/update/settings",
                json={"version": "1.1.0", "fields": ["concurrency"]},
            )
            assert applied.status_code == 200, applied.text
            assert (await client.get(f"{SERVICES}/{service_id}")).json()["cpus"] == 4
