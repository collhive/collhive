"""Helper files in an update from a newer definition version: the update REPLACES the record's
helper files with the definition's (added, changed, removed down to none), the preview lists each
file, an older definition that cannot state them leaves the record's own alone, and an update whose
helpers fail validation changes nothing. Both kinds."""

from __future__ import annotations

import hashlib
import random
import string

import pytest
import yaml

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
from backend.tests.integration.definition_sources.test_updates import (
    _import_service,
    _source,
    smb_v11,
)

pytestmark = pytest.mark.asyncio


def _listing(helpers: dict[str, str]) -> list[dict]:
    return [
        {
            "path": path,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "size": len(text.encode()),
            **({"executable": True} if path.endswith(".sh") else {}),
        }
        for path, text in helpers.items()
    ]


def _with_helpers(files: dict[str, bytes], version: str, helpers: dict[str, str], requires):
    """*files* as *version*, carrying *helpers* (listed, and under ``helpers/``)."""
    document = yaml.safe_load(files["definition.yaml"])
    document["requires"] = {**document["requires"], **requires}
    if helpers:
        document["helpers"] = _listing(helpers)
    else:
        document.pop("helpers", None)
    document.pop("version", None)
    out = bump(files, version, **document)
    out = {k: v for k, v in out.items() if not k.startswith("helpers/")}
    return {**out, **{f"helpers/{p}": t.encode() for p, t in helpers.items()}}


WORKSPACE = {"requires": {"definition_schema": 3}}
SERVICE = {"context_api": 6}


async def _setup(client, source_fixture, kind):
    sid = await _source(client)
    if kind == "workspace":
        base = fixture_files("text_tools")
        use = {
            "source_id": sid,
            "kind": "workspace",
            "definition_id": "text-tools",
            "version": "1.0.0",
            "display_name": "Text",
        }
        out = await client.post(f"{DEFS}/catalog/use", json=use)
        assert out.status_code == 201, out.text
        return sid, out.json()["server_id"], base
    return sid, await _import_service(client, sid), smb_v11()


def _route(kind):
    return ENVS if kind == "workspace" else SERVICES


def _requires(kind):
    return WORKSPACE["requires"] if kind == "workspace" else SERVICE


async def _listing_of(client, kind, server_id) -> dict[str, tuple[str, bool]]:
    files = (await client.get(f"{_route(kind)}/{server_id}/helper-files")).json()["files"]
    out = {}
    for f in files:
        content = (await client.get(f"{_route(kind)}/{server_id}/helper-files/{f['path']}")).json()
        out[f["path"]] = (content["content"], f["executable"])
    return out


@pytest.mark.parametrize("kind", ["workspace", "service"])
async def test_an_update_adds_changes_and_removes_helper_files(
    db, admin, audit, source_fixture, kind
):
    async with client_for(make_app(admin)) as client:
        sid, server_id, base = await _setup(client, source_fixture, kind)
        route = _route(kind)
        assert await _listing_of(client, kind, server_id) == {}

        async def move_to(version: str, helpers: dict[str, str]):
            source_fixture.add_version(
                _with_helpers(base, version, helpers, _requires(kind)),
                requires={
                    "definition_schema": 3 if kind == "workspace" else 1,
                    **({"context_api": 6} if kind == "service" else {}),
                },
            )
            await client.post(f"{SOURCES}/{sid}/refresh")
            preview = (await client.get(f"{route}/{server_id}/update-preview")).json()
            applied = await client.post(f"{route}/{server_id}/update", json={})
            assert applied.status_code == 200, applied.text
            return preview

        # 1.1.0 adds two helper files.
        first = {"lib/util.py": "X = 1\n", "bin/run.sh": "echo hi\n"}
        preview = await move_to("1.1.0", first)
        fields = {c["field"]: c for c in preview["package_changes"]}
        assert {"helpers.lib/util.py", "helpers.bin/run.sh"} <= set(fields)
        assert fields["helpers.lib/util.py"]["before"] == "(none)"
        assert await _listing_of(client, kind, server_id) == {
            "lib/util.py": ("X = 1\n", False),
            "bin/run.sh": ("echo hi\n", True),
        }

        # 1.2.0 changes one, drops one, adds one.
        second = {"lib/util.py": "X = 2\n", "conf/a.json": "{}\n"}
        preview = await move_to("1.2.0", second)
        fields = {c["field"]: c for c in preview["package_changes"]}
        assert fields["helpers.lib/util.py"]["after"].endswith("(new version)")
        assert fields["helpers.bin/run.sh"]["after"] == "(none)"
        assert fields["helpers.conf/a.json"]["before"] == "(none)"
        assert await _listing_of(client, kind, server_id) == {
            "lib/util.py": ("X = 2\n", False),
            "conf/a.json": ("{}\n", False),
        }

        # 1.3.0 states none (a definition of a version that knows helpers): they all go.
        preview = await move_to("1.3.0", {})
        assert {c["field"] for c in preview["package_changes"]} >= {
            "helpers.lib/util.py",
            "helpers.conf/a.json",
        }
        assert await _listing_of(client, kind, server_id) == {}
        got = (await client.get(f"{route}/{server_id}")).json()
        assert got["helper_files"] == []


@pytest.mark.parametrize("kind", ["workspace", "service"])
async def test_a_definition_that_predates_helpers_leaves_the_records_own_alone(
    db, admin, audit, source_fixture, kind
):
    async with client_for(make_app(admin)) as client:
        sid, server_id, base = await _setup(client, source_fixture, kind)
        route = _route(kind)
        put = await client.put(
            f"{route}/{server_id}/helper-files/mine.txt",
            json={"content": "kept\n", "executable": False, "rename_to": None},
        )
        assert put.status_code == 200, put.text
        # 1.1.0 with no helpers and the OLD declared requirements.
        source_fixture.add_version(bump(base, "1.1.0", description="newer"))
        await client.post(f"{SOURCES}/{sid}/refresh")
        applied = await client.post(f"{route}/{server_id}/update", json={})
        assert applied.status_code == 200, applied.text
        assert await _listing_of(client, kind, server_id) == {"mine.txt": ("kept\n", False)}


@pytest.mark.parametrize("kind", ["workspace", "service"])
async def test_an_update_whose_helpers_fail_validation_changes_nothing(
    db, admin, audit, source_fixture, kind
):
    rng = random.Random(7)
    # Each file is within its own limit; together they are over the total.
    big = {f"big{n}.txt": "".join(rng.choices(string.ascii_letters, k=250_000)) for n in range(5)}
    async with client_for(make_app(admin)) as client:
        sid, server_id, base = await _setup(client, source_fixture, kind)
        route = _route(kind)
        await client.put(
            f"{route}/{server_id}/helper-files/mine.txt",
            json={"content": "kept\n", "executable": False, "rename_to": None},
        )
        before = (await client.get(f"{route}/{server_id}")).json()
        source_fixture.add_version(
            _with_helpers(base, "1.1.0", big, _requires(kind)),
            requires={
                "definition_schema": 3 if kind == "workspace" else 1,
                **({"context_api": 6} if kind == "service" else {}),
            },
        )
        await client.post(f"{SOURCES}/{sid}/refresh")
        refused = await client.post(f"{route}/{server_id}/update", json={})
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "definition_invalid", detail
        assert "helper files" in detail["message"], detail
        after = (await client.get(f"{route}/{server_id}")).json()
        assert await _listing_of(client, kind, server_id) == {"mine.txt": ("kept\n", False)}
        # Nothing else moved either: no new version, no new build, the same imported version.
        for key in ("imported_from", "image_hash", "latest_revision", "latest_build", "source"):
            if key in before:
                assert after[key] == before[key], key
    assert BASE_URL
