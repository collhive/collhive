"""Helper files of a workspace and of a service draft: the admin API (list, read, write, rename,
delete, the structured 422), what an edit queues (a build / a new version), the audit rows
(no content), the Studio Assistant tools and their confirm gate, and the definitions import and
export round trip. The database and the validators are real."""

from __future__ import annotations

import asyncio
import io
import os
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import HELPER_FILE_MAX_BYTES, HELPER_FILES_MAX_COUNT
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.services import ServiceRevision
from backend.main import create_app
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_ENVS = "/api/admin/tools/environments"
_SERVICES = "/api/admin/tools/services"
_DEFS = "/api/admin/tools/definitions"
_SCRIPT = "#!/bin/sh\necho hi\n"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def payloads(self, action_type: AdminActionType) -> list[dict]:
        return [c["confirmed_payload"] for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.execution_environments.write_admin_action", recorder),
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.definitions.write_admin_action", recorder),
    ):
        yield recorder


def _app(user, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


async def _environment(client, name="Scripts") -> str:
    created = await client.post(
        _ENVS,
        json={
            "display_name": name,
            "tools": [{"name": "go", "argv_template": ["/opt/collhive/definition/run.sh"]}],
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _service(client, name="Helpers svc", runtime="python") -> str:
    source = "from collhive import tool\n" if runtime == "python" else "export const a = 1\n"
    created = await client.post(
        _SERVICES, json={"display_name": name, "runtime": runtime, "source": source}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _latest_revision(db, service_id: str) -> ServiceRevision:
    rows = (
        (
            await db.execute(
                select(ServiceRevision)
                .where(ServiceRevision.service_id == uuid.UUID(service_id))
                .order_by(ServiceRevision.number.desc())
            )
        )
        .scalars()
        .all()
    )
    return rows[0]


def _put(content="x", executable=False, rename_to=None) -> dict:
    return {"content": content, "executable": executable, "rename_to": rename_to}


async def _add(client, collection: str, path: str, content="x", executable=False):
    """Create the file at *path* (POST on the collection): the only way to add one."""
    return await client.post(
        f"{collection}/helper-files",
        json={"path": path, "content": content, "executable": executable},
    )


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_helper_route(db):
    user = await make_user(db)
    some = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        for base in (_ENVS, _SERVICES):
            url = f"{base}/{some}/helper-files"
            assert (await client.get(url)).status_code == 403
            assert (await client.get(f"{url}/a.py")).status_code == 403
            assert (await client.put(f"{url}/a.py", json=_put())).status_code == 403
            posted = await client.post(url, json={"path": "a.py", "content": "x"})
            assert posted.status_code == 403
            assert (await client.delete(f"{url}/a.py")).status_code == 403


@pytest.mark.asyncio
async def test_workspace_helper_files_crud_and_the_build_each_edit_queues(db, admin, audit):
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        url = f"{_ENVS}/{env}/helper-files"

        empty = (await client.get(url)).json()
        assert empty["files"] == [] and empty["placed_at"] == "/opt/collhive/definition"
        assert empty["max_files"] == HELPER_FILES_MAX_COUNT

        written = await _add(client, url[: -len("/helper-files")], "run.sh", _SCRIPT, True)
        assert written.status_code == 201, written.text
        (entry,) = written.json()["files"]
        assert (entry["path"], entry["size"], entry["executable"]) == ("run.sh", len(_SCRIPT), True)
        assert len(entry["sha256"]) == 64 and "content" not in entry

        read = (await client.get(f"{url}/run.sh")).json()
        assert (read["content"], read["executable"]) == (_SCRIPT, True)
        assert (await client.get(f"{url}/nope.sh")).status_code == 404

        # Each edit changes the image: a build is queued with the files FROZEN on it.
        builds = (
            (await db.execute(select(EnvironmentBuild).order_by(EnvironmentBuild.created_at)))
            .scalars()
            .all()
        )
        assert [b.helper_files for b in builds][-1] == [
            {"path": "run.sh", "content": _SCRIPT, "executable": True}
        ]
        hashes = {b.image_hash for b in builds}

        # Replace, then rename (the content stays, the path moves).
        assert (await client.put(f"{url}/run.sh", json=_put("echo 2\n", True))).status_code == 200
        renamed = await client.put(
            f"{url}/run.sh", json=_put("echo 2\n", True, rename_to="bin/run.sh")
        )
        assert [f["path"] for f in renamed.json()["files"]] == ["bin/run.sh"]
        assert (await client.get(f"{url}/run.sh")).status_code == 404

        # The workspace's own response lists them too (no content).
        shown = (await client.get(f"{_ENVS}/{env}")).json()["helper_files"]
        assert [f["path"] for f in shown] == ["bin/run.sh"]
        assert all("content" not in f for f in shown)

        # A second file keeps the first (each edit applies to the list as it is).
        await _add(client, url[: -len("/helper-files")], "lib.txt", "data")
        assert [f["path"] for f in (await client.get(url)).json()["files"]] == [
            "bin/run.sh",
            "lib.txt",
        ]
        deleted = await client.delete(f"{url}/bin/run.sh")
        assert [f["path"] for f in deleted.json()["files"]] == ["lib.txt"]
        assert (await client.delete(f"{url}/bin/run.sh")).status_code == 404

        builds = (await db.execute(select(EnvironmentBuild.image_hash))).scalars().all()
        assert len(set(builds)) > len(hashes)

    # The audit rows carry the path, size, sha256 and flag - never a content.
    updates = audit.payloads(AdminActionType.EXECUTION_ENVIRONMENT_UPDATED)
    assert updates
    for payload in updates:
        text = repr(payload)
        assert "echo" not in text and "data" not in text.replace("helper_files", "")
    first = updates[0]
    assert first["helper_files"][0]["path"] == "run.sh"
    assert set(first["helper_files"][0]) == {"path", "size", "sha256", "executable"}
    assert first["previous_helper_files"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "content", "code"),
    [
        (".hidden", "x", "helper_path_invalid"),
        ("a/b/c/d/e.txt", "x", "helper_path_invalid"),
        ("definition.yaml", "x", "helper_path_reserved"),
        ("bin.dat", "a\x00b", "helper_not_text"),
        ("big.txt", "x" * (HELPER_FILE_MAX_BYTES + 1), "helper_file_too_large"),
    ],
)
async def test_a_refused_file_is_a_structured_422_naming_the_file(db, admin, path, content, code):
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        response = await _add(client, f"{_ENVS}/{env}", path, content)
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert detail["code"] == code
        assert detail["field"].startswith("helper_files")
        assert path[:20] in detail["message"] or "helper" in detail["message"].lower()
        assert (await client.get(f"{_ENVS}/{env}/helper-files")).json()["files"] == []


@pytest.mark.asyncio
async def test_case_insensitive_duplicates_and_folder_conflicts_are_refused(db, admin):
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        url = f"{_ENVS}/{env}/helper-files"
        assert (await _add(client, url[: -len("/helper-files")], "Tools.py")).status_code == 201
        # Renaming a second file onto the first's path, ignoring case.
        assert (await _add(client, url[: -len("/helper-files")], "other.py")).status_code == 201
        clash = await client.put(f"{url}/other.py", json=_put(rename_to="tools.PY"))
        assert (clash.status_code, clash.json()["detail"]["code"]) == (422, "helper_duplicate")
        folder = await _add(client, url[: -len("/helper-files")], "Tools.py/x.py")
        assert (folder.status_code, folder.json()["detail"]["code"]) == (
            422,
            "helper_folder_conflict",
        )


@pytest.mark.asyncio
async def test_the_file_count_limit(db, admin):
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        body = {
            "helper_files": [
                {"path": f"f{n}.txt", "content": "x", "executable": False}
                for n in range(HELPER_FILES_MAX_COUNT)
            ]
        }
        assert (await client.patch(f"{_ENVS}/{env}", json=body)).status_code == 200
        over = await _add(client, f"{_ENVS}/{env}", "one-more.txt")
        assert (over.status_code, over.json()["detail"]["code"]) == (422, "helper_too_many")


@pytest.mark.asyncio
async def test_service_helper_files_version_with_the_code(db, admin, audit):
    async with _client(_app(admin)) as client:
        service = await _service(client)
        url = f"{_SERVICES}/{service}/helper-files"
        before = await _latest_revision(db, service)
        before_id, before_hash = before.id, before.source_hash
        assert before.helper_files == []

        written = await _add(client, url[: -len("/helper-files")], "helper_module.py", "X = 1\n")
        assert written.status_code == 201, written.text
        assert written.json()["placed_at"].startswith("/work")
        after = await _latest_revision(db, service)
        # A new version, with the helper frozen on it and in its source hash.
        assert after.number == before.number + 1
        assert after.helper_files == [
            {"path": "helper_module.py", "content": "X = 1\n", "executable": False}
        ]
        assert after.source_hash != before.source_hash

        changed = await client.put(f"{url}/helper_module.py", json=_put("X = 2\n"))
        assert changed.status_code == 200
        third = await _latest_revision(db, service)
        assert third.source_hash not in {before.source_hash, after.source_hash}

        # The service's entry file name is reserved; so is a stray executable flag type.
        reserved = await _add(client, url[: -len("/helper-files")], "service.py")
        assert (reserved.status_code, reserved.json()["detail"]["code"]) == (
            422,
            "helper_path_reserved",
        )

        # Removing the file brings back the first version's hash (the same source and image).
        await client.delete(f"{url}/helper_module.py")
        # The same source and image as the first version: that version is reused, not copied.
        same = (
            (
                await db.execute(
                    select(ServiceRevision).where(
                        ServiceRevision.service_id == uuid.UUID(service),
                        ServiceRevision.source_hash == before_hash,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [r.id for r in same] == [before_id]

        shown = (await client.get(f"{_SERVICES}/{service}")).json()["helper_files"]
        assert shown == []

    updates = audit.payloads(AdminActionType.SERVICE_UPDATED)
    assert any(p.get("helper_files") for p in updates)
    assert "X = 1" not in repr(updates) and "X = 2" not in repr(updates)


@pytest.mark.asyncio
async def test_the_node_entry_file_is_reserved_for_a_node_service(db, admin):
    async with _client(_app(admin)) as client:
        service = await _service(client, "Node svc", runtime="node")
        url = f"{_SERVICES}/{service}/helper-files"
        assert (await _add(client, url[: -len("/helper-files")], "service.mjs")).status_code == 422
        assert (
            await _add(client, url[: -len("/helper-files")], "helper.mjs", "export {}")
        ).status_code == 201
        # service.py is only a normal name for a node service.
        assert (await _add(client, url[: -len("/helper-files")], "service.py")).status_code == 201


# --- the Studio Assistant ------------------------------------------------------------------------


def _ctx() -> AdminToolAuditCtx:
    return AdminToolAuditCtx(audit_event_id=uuid.uuid4())


async def _run(tool_name: str, args: dict, actor, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        get_admin_tool(tool_name), args, actor=actor, audit_ctx=_ctx(), **kwargs
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


async def _approve(_tool, _args) -> bool:
    return True


async def _decline(_tool, _args) -> bool:
    return False


@pytest.mark.asyncio
async def test_the_assistant_reads_directly_and_writes_only_after_the_admin_confirms(db, admin):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        service = await _service(client)
    for kind, key, ident in (
        ("environment", "environment_id", env),
        ("service", "service_id", service),
    ):
        write = {key: ident, "path": "lib/a.txt", "content": "secret body", "executable": True}
        for name in (f"write_{kind}_helper_file", f"delete_{kind}_helper_file"):
            assert get_admin_tool(name).mutating is True
        for name in (f"list_{kind}_helper_files", f"read_{kind}_helper_file"):
            assert get_admin_tool(name).mutating is False

        # No confirmation, or a declined one: nothing is written.
        blocked = await _run(f"write_{kind}_helper_file", write, actor)
        assert blocked.status != "success", blocked
        declined = await _run(f"write_{kind}_helper_file", write, actor, confirm_cb=_decline)
        assert declined.status != "success"
        listed = await _run(f"list_{kind}_helper_files", {key: ident}, actor)
        assert listed.status == "success" and listed.payload.files == []

        approved = await _run(f"write_{kind}_helper_file", write, actor, confirm_cb=_approve)
        assert approved.status == "success", approved
        assert [f["path"] for f in approved.payload["files"]] == ["lib/a.txt"]
        assert "secret body" not in repr(approved.payload)

        read = await _run(f"read_{kind}_helper_file", {key: ident, "path": "lib/a.txt"}, actor)
        assert read.status == "success" and read.payload.content == "secret body"

        refused = await _run(
            f"write_{kind}_helper_file", {**write, "path": ".bad"}, actor, confirmed=True
        )
        assert refused.status == "error" and "helper" in repr(refused).lower()

        gone = await _run(
            f"delete_{kind}_helper_file",
            {key: ident, "path": "lib/a.txt"},
            actor,
            confirmed=True,
        )
        assert gone.status == "success" and gone.payload["files"] == []


@pytest.mark.asyncio
async def test_a_written_file_never_reaches_the_confirm_card(db, admin):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        env = await _environment(client)
    tool = get_admin_tool("write_environment_helper_file")
    args = tool.input_model(environment_id=env, path="a.txt", content="TOPSECRET")
    details = await tool.confirm_details(args, actor=actor)
    shown = repr(details)
    assert "TOPSECRET" not in shown and "a.txt" in shown


# --- definitions: import, export, the round trip -----

_HELPERS = {"tools/run.sh": "echo hi\n", "lib.py": "X = 1\n"}


def _workspace_zip(schema=3, extra=None, drop=None) -> bytes:
    import hashlib

    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    document["requires"] = {"definition_schema": schema}
    document["helpers"] = [
        {
            "path": p,
            "sha256": hashlib.sha256(c.encode()).hexdigest(),
            "size": len(c.encode()),
            **({"executable": True} if p.endswith(".sh") else {}),
        }
        for p, c in _HELPERS.items()
    ]
    files: dict[str, bytes | str] = {
        "definition.yaml": yaml.safe_dump(document),
        **{f"helpers/{p}": c for p, c in _HELPERS.items() if p != drop},
        **(extra or {}),
    }
    return zip_files(files)


def _upload(data: bytes) -> dict:
    return {"file": ("definition.zip", data, "application/zip")}


def _unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


@pytest.mark.asyncio
async def test_a_workspace_with_helpers_imports_exports_and_imports_again(db, admin):
    async with _client(_app(admin)) as client:
        preview = await client.post(f"{_DEFS}/preview", files=_upload(_workspace_zip()))
        assert preview.status_code == 200, preview.text
        assert preview.json()["compatible"] is True
        imported = await client.post(f"{_DEFS}/import", files=_upload(_workspace_zip()))
        assert imported.status_code == 201, imported.text
        env = imported.json()["server_id"]

        listing = (await client.get(f"{_ENVS}/{env}/helper-files")).json()
        assert {f["path"]: f["executable"] for f in listing["files"]} == {
            "tools/run.sh": True,
            "lib.py": False,
        }
        assert (await client.get(f"{_ENVS}/{env}/helper-files/lib.py")).json()["content"] == (
            "X = 1\n"
        )

        exported = await client.get(f"{_ENVS}/{env}/export")
        assert exported.status_code == 200
        files = _unzip(exported.content)
        assert files["helpers/lib.py"] == b"X = 1\n"
        assert files["helpers/tools/run.sh"] == b"echo hi\n"
        document = yaml.safe_load(files["definition.yaml"])
        # The export declares exactly what it needs.
        assert document["requires"]["definition_schema"] == 3
        assert {h["path"] for h in document["helpers"]} == set(_HELPERS)

        again = await client.post(
            f"{_DEFS}/import",
            files=_upload(exported.content),
            data={"display_name": "Second copy"},
        )
        assert again.status_code == 201, again.text
        second = (await client.get(f"{_ENVS}/{again.json()['server_id']}/helper-files")).json()
        assert [(f["path"], f["sha256"], f["executable"]) for f in second["files"]] == [
            (f["path"], f["sha256"], f["executable"]) for f in listing["files"]
        ]


@pytest.mark.asyncio
async def test_a_workspace_without_helpers_still_exports_schema_1(db, admin):
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        exported = await client.get(f"{_ENVS}/{env}/export")
    files = _unzip(exported.content)
    document = yaml.safe_load(files["definition.yaml"])
    assert document["requires"]["definition_schema"] == 1
    assert "helpers" not in document and not [n for n in files if n.startswith("helpers/")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"drop": "lib.py"}, "helper_file_missing"),
        ({"extra": {"helpers/extra.txt": "not listed"}}, "zip_unknown_file"),
        ({"schema": 2}, "definition_invalid"),
    ],
)
async def test_import_refuses_missing_extra_and_under_declared_helpers(db, admin, kwargs, code):
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            response = await client.post(
                f"{_DEFS}/{route}", files=_upload(_workspace_zip(**kwargs))
            )
            assert response.status_code == 422, response.text
            assert response.json()["detail"]["code"] == code
        listing = await client.get(_ENVS)
        assert listing.json() == []


@pytest.mark.asyncio
async def test_a_service_with_helpers_exports_context_api_6_and_round_trips(db, admin):
    async with _client(_app(admin)) as client:
        service = await _service(client, "Exporting")
        await _add(client, f"{_SERVICES}/{service}", "helper_module.py", "X = 1\n")
        exported = await client.get(f"{_SERVICES}/{service}/export")
        assert exported.status_code == 200, exported.text
        files = _unzip(exported.content)
        document = yaml.safe_load(files["definition.yaml"])
        assert document["requires"]["context_api"] == 6
        assert files["helpers/helper_module.py"] == b"X = 1\n"

        imported = await client.post(
            f"{_DEFS}/import", files=_upload(exported.content), data={"display_name": "Copy"}
        )
        assert imported.status_code == 201, imported.text
        copy = imported.json()["server_id"]
        read = await client.get(f"{_SERVICES}/{copy}/helper-files/helper_module.py")
        assert read.json()["content"] == "X = 1\n"
        assert SimpleNamespace  # (keeps the import used when the checks above change)


@pytest.mark.asyncio
async def test_a_service_without_helpers_exports_no_helper_key(db, admin):
    async with _client(_app(admin)) as client:
        service = await _service(client, "Plain")
        files = _unzip((await client.get(f"{_SERVICES}/{service}/export")).content)
    document = yaml.safe_load(files["definition.yaml"])
    assert "helpers" not in document
    assert not [n for n in files if n.startswith("helpers/")]


# --- no content in a card, a trace or an audit row ---------------------------------------------

_SECRET = "TOP-SECRET-BODY-12345"


class _Traces:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def __call__(self, audit_event_id, seq, event_type, actor, payload) -> None:
        self.events.append((event_type, payload))

    def text(self) -> str:
        return repr(self.events)


@pytest.fixture
def traces():
    recorder = _Traces()
    with patch("backend.admin_agent.tools.wrapper.write_trace_event", recorder):
        yield recorder


def _two_files(secret: str = _SECRET) -> list[dict]:
    return [
        {"path": "lib/a.py", "content": f"A = '{secret}'\n", "executable": False},
        {"path": "bin/b.sh", "content": f"echo {secret}\n", "executable": True},
    ]


def _confirm_events(traces: _Traces) -> list[dict]:
    return [p for t, p in traces.events if str(getattr(t, "value", t)) == "admin_confirm"]


@pytest.mark.asyncio
async def test_no_helper_content_reaches_a_card_a_trace_or_an_audit_row(db, admin, audit, traces):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        service = await _service(client)
    env_tool = [{"name": "go", "argv_template": ["/opt/collhive/definition/run.sh"]}]
    cases = [
        (
            "write_environment_helper_file",
            {"environment_id": env, "path": "lib/a.txt", "content": _SECRET, "executable": False},
        ),
        (
            "write_service_helper_file",
            {"service_id": service, "path": "lib/a.txt", "content": _SECRET, "executable": True},
        ),
        (
            "create_environment",
            {"display_name": "Made", "tools": env_tool, "helper_files": _two_files()},
        ),
        ("update_environment", {"environment_id": env, "helper_files": _two_files()}),
        (
            "create_service",
            {
                "display_name": "Made svc",
                "runtime": "python",
                "source": "from collhive import tool\n",
                "helper_files": _two_files(),
            },
        ),
        ("update_service", {"service_id": service, "helper_files": _two_files()}),
        # A second, one-file update: the shape that once printed its content.
        ("update_service", {"service_id": service, "helper_files": _two_files()[:1]}),
        ("delete_service_helper_file", {"service_id": service, "path": "lib/a.py"}),
    ]
    for name, args in cases:
        tool = get_admin_tool(name)
        parsed = tool.input_model(**args)
        if tool.confirm_details is not None:
            card = await tool.confirm_details(parsed, actor=actor)
            assert _SECRET not in repr(card.rows) + repr(card.notes), name
        result = await _run(name, args, actor, confirm_cb=_approve)
        assert result.status == "success", (name, result)

    assert traces.events and _confirm_events(traces), "the confirm events were recorded"
    assert _SECRET not in traces.text(), "a trace holds helper content"
    assert _SECRET not in repr(audit.calls), "an audit row holds helper content"


@pytest.mark.asyncio
async def test_the_cards_list_each_file_by_path_size_hash_and_flag(db, admin, traces):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        service = await _service(client)
    for name, key, ident in (
        ("update_environment", "environment_id", env),
        ("update_service", "service_id", service),
    ):
        tool = get_admin_tool(name)
        card = await tool.confirm_details(
            tool.input_model(**{key: ident, "helper_files": _two_files()}), actor=actor
        )
        [row] = [r for r in card.rows if r[0] == "Helper files"]
        assert "lib/a.py" in row[2] and "bin/b.sh" in row[2] and "executable" in row[2]
        assert "bytes" in row[2]
        assert row[1] == "none"
    # A service's helper change is a new version, like its code.
    tool = get_admin_tool("update_service")
    card = await tool.confirm_details(
        tool.input_model(service_id=service, helper_files=_two_files()), actor=actor
    )
    assert any("unpublished draft" in n for n in card.notes)
    # The trace keeps the labels only.
    result = await _run(
        "update_service",
        {"service_id": service, "helper_files": _two_files()},
        actor,
        confirm_cb=_approve,
    )
    assert result.status == "success"
    [event] = _confirm_events(traces)
    assert event["confirm_rows"] == [["Helper files"]] and "lib/a.py" not in repr(event)


@pytest.mark.asyncio
async def test_the_write_card_says_replaces_when_the_file_exists(db, admin):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        service = await _service(client)
        assert (await _add(client, f"{_SERVICES}/{service}", "lib/a.txt", "old")).status_code == 201
    tool = get_admin_tool("write_service_helper_file")
    fresh = await tool.confirm_details(
        tool.input_model(service_id=service, path="lib/new.txt", content="x"), actor=actor
    )
    assert fresh.notes == ["Creates a new helper file in the service draft."]
    # Case-insensitive: the existing file is the one replaced.
    again = await tool.confirm_details(
        tool.input_model(service_id=service, path="LIB/A.txt", content="new body"), actor=actor
    )
    assert again.notes[0].startswith("Replaces the existing helper file 'lib/a.txt'")
    assert "new body" not in repr(again.rows) + repr(again.notes)


@pytest.mark.asyncio
async def test_adding_a_file_never_replaces_one_and_a_put_still_does(db, admin):
    async with _client(_app(admin)) as client:
        for base, ident in (
            (_ENVS, await _environment(client)),
            (_SERVICES, await _service(client)),
        ):
            url = f"{base}/{ident}/helper-files"
            body = {"path": "lib/a.txt", "content": "first", "executable": False}
            assert (await client.post(url, json=body)).status_code == 201
            for path in ("lib/a.txt", "LIB/A.TXT"):
                clash = await client.post(url, json={**body, "path": path, "content": "second"})
                assert clash.status_code == 409, clash.text
            listed = (await client.get(url)).json()
            assert [f["path"] for f in listed["files"]] == ["lib/a.txt"]
            read = (await client.get(f"{url}/lib/a.txt")).json()
            assert read["content"] == "first"
            # An edit of the file in place (PUT) replaces it.
            put = await client.put(f"{url}/lib/a.txt", json=_put("third"))
            assert put.status_code == 200
            assert (await client.get(f"{url}/lib/a.txt")).json()["content"] == "third"
            # A refused file is a 422 on create as on replace.
            assert (await client.post(url, json={**body, "path": ".bad"})).status_code == 422


@pytest.mark.asyncio
async def test_a_put_to_a_missing_path_is_a_404_and_creates_nothing(db, admin):
    async with _client(_app(admin)) as client:
        for base, ident in (
            (_ENVS, await _environment(client)),
            (_SERVICES, await _service(client)),
        ):
            url = f"{base}/{ident}/helper-files"
            missing = await client.put(f"{url}/gone.txt", json=_put("x"))
            assert missing.status_code == 404, missing.text
            renaming = await client.put(f"{url}/gone.txt", json=_put("x", rename_to="new.txt"))
            assert renaming.status_code == 404
            assert (await client.get(url)).json()["files"] == []


@pytest.mark.asyncio
async def test_the_assistant_write_follows_what_the_approved_card_showed(db, admin):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        service = await _service(client)
        collection = f"{_SERVICES}/{service}"
        await _add(client, collection, "lib/a.txt", "old")
        args = {"service_id": service, "path": "lib/a.txt", "content": "new"}

        async def delete_during_confirm(_tool, _args) -> bool:
            assert (await client.delete(f"{collection}/helper-files/lib/a.txt")).status_code == 200
            return True

        # The card said "Replaces"; the file is deleted while it is open: refused, not re-created.
        refused = await _run(
            "write_service_helper_file", args, actor, confirm_cb=delete_during_confirm
        )
        assert refused.status == "error", refused
        assert (await client.get(f"{collection}/helper-files")).json()["files"] == []

        async def create_during_confirm(_tool, _args) -> bool:
            assert (await _add(client, collection, "lib/b.txt", "theirs")).status_code == 201
            return True

        # The card said "Creates"; another admin created the file meanwhile: refused, kept.
        args = {**args, "path": "lib/b.txt"}
        refused = await _run(
            "write_service_helper_file", args, actor, confirm_cb=create_during_confirm
        )
        assert refused.status == "error", refused
        assert (await client.get(f"{collection}/helper-files/lib/b.txt")).json()[
            "content"
        ] == "theirs"


@pytest.mark.asyncio
async def test_the_environment_assistant_write_follows_what_the_approved_card_showed(db, admin):
    actor = make_actor(admin)
    async with _client(_app(admin)) as client:
        env = await _environment(client)
        collection = f"{_ENVS}/{env}"
        await _add(client, collection, "lib/a.txt", "old")
        args = {"environment_id": env, "path": "lib/a.txt", "content": "new"}

        async def delete_during_confirm(_tool, _args) -> bool:
            assert (await client.delete(f"{collection}/helper-files/lib/a.txt")).status_code == 200
            return True

        # The card said "Replaces"; the file is deleted while it is open: refused, not re-created.
        refused = await _run(
            "write_environment_helper_file", args, actor, confirm_cb=delete_during_confirm
        )
        assert refused.status == "error", refused
        assert (await client.get(f"{collection}/helper-files")).json()["files"] == []

        async def create_during_confirm(_tool, _args) -> bool:
            assert (await _add(client, collection, "lib/b.txt", "theirs")).status_code == 201
            return True

        # The card said "Creates"; another admin created the file meanwhile: refused, kept.
        args = {**args, "path": "lib/b.txt"}
        refused = await _run(
            "write_environment_helper_file", args, actor, confirm_cb=create_during_confirm
        )
        assert refused.status == "error", refused
        assert (await client.get(f"{collection}/helper-files/lib/b.txt")).json()[
            "content"
        ] == "theirs"
