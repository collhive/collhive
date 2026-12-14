"""Pip and npm packages in an environment's image: the REST
validation, the build job (the definition sent to the runner, the installed
versions and the failure message stored), the image status, the text the
model is told in a real persona turn, and the Admin Assistant's tools.

The runner client is the only fake; the database, the services and the
orchestrator loop are real. A real image build needs a Docker daemon (see
``test_environment_jobs_docker.py``).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.execution_environments as svc
from backend import orchestrator
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.agents.groups.base import PersonaSubagent
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AdminAction
from backend.environments.context import SessionOwner, session_owner
from backend.environments.image import image_hash, image_tag
from backend.main import create_app
from backend.sandbox_runner.schemas import BuildImageRequest, BuildImageResponse
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_builds as builds
from backend.services.errors import ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import (
    SessionRunner,
    make_conversation,
    use_runner,
)
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_environment_helpers import _description, _script
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/environments"
BASE_IMAGE = "debian:trixie-slim"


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Runner(SessionRunner):
    """The session fixtures' fake runner; a build can be made to fail."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_with: str | None = None

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        if self.fail_with is not None:
            self.builds.append(request)
            return BuildImageResponse(
                outcome="failed",
                image="x",
                log_tail="ERROR: No matching distribution found for pandas==3.1.0\n",
                error=self.fail_with,
            )
        return await super().build_image(request)


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Env {uuid.uuid4().hex[:6]}",
        "exec_tool_enabled": True,
        "tools": [EnvironmentToolSpec(name="py_version", argv_template=["python3", "-V"])],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _drain(runner: SessionRunner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as caught:
        await coro
    return caught.value.detail


# --- the service: validation ----------------------------------------------------------


async def test_create_with_both_runtimes_stores_and_reports_everything(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(
            python_enabled=True,
            node_enabled=True,
            pip_packages=["pandas==2.2.3", "requests"],
            npm_packages=["lodash@4.17.21"],
            allow_install_scripts=True,
        ),
    )
    assert (created.python_enabled, created.node_enabled) == (True, True)
    assert created.pip_packages == ["pandas==2.2.3", "requests"]
    assert created.npm_packages == ["lodash@4.17.21"]
    assert created.allow_install_scripts is True
    assert created.image_hash == image_hash(
        BASE_IMAGE,
        [],
        python_enabled=True,
        node_enabled=True,
        pip_packages=["pandas==2.2.3", "requests"],
        npm_packages=["lodash@4.17.21"],
        allow_install_scripts=True,
    )
    assert created.installed is None  # nothing built yet
    got = await svc.get_execution_environment(created.id)
    assert got.pip_packages == created.pip_packages


async def test_the_422_names_the_offending_entry(db):
    admin = await _admin(db)
    detail = await _refusal(
        svc.create_execution_environment(
            admin,
            _create(python_enabled=True, pip_packages=["pandas", "git+https://evil/x"]),
        )
    )
    assert (detail["code"], detail["field"]) == ("pip_package_invalid", "pip_packages[1]")
    assert "git+https://evil/x" in detail["message"]
    detail = await _refusal(
        svc.create_execution_environment(
            admin, _create(node_enabled=True, npm_packages=["a", "b", "lodash@https://x/y.tgz"])
        )
    )
    assert (detail["code"], detail["field"]) == ("npm_package_invalid", "npm_packages[2]")
    detail = await _refusal(
        svc.create_execution_environment(
            admin, _create(python_enabled=True, pip_packages=["Foo_Bar", "foo-bar==1"])
        )
    )
    assert detail["code"] == "pip_package_duplicate"


async def test_a_list_with_its_box_off_is_refused_on_create_and_patch(db):
    admin = await _admin(db)
    detail = await _refusal(
        svc.create_execution_environment(admin, _create(pip_packages=["pandas"]))
    )
    assert (detail["code"], detail["field"]) == ("python_disabled_with_packages", "pip_packages")
    detail = await _refusal(
        svc.create_execution_environment(admin, _create(npm_packages=["lodash"]))
    )
    assert detail["code"] == "node_disabled_with_packages"

    created = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    # Unchecking the box alone leaves a hidden list: refused.
    detail = await _refusal(
        svc.update_execution_environment(
            admin, created.id, ExecutionEnvironmentPatch(python_enabled=False)
        )
    )
    assert detail["code"] == "python_disabled_with_packages"
    # Unchecking and clearing in one save is the supported way.
    off = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(python_enabled=False, pip_packages=[]),
    )
    assert off.python_enabled is False and off.pip_packages == []
    assert off.image_hash == image_hash(BASE_IMAGE, [])  # back to the plain hash


async def test_each_new_field_changes_the_hash_and_queues_a_build(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    seen = {created.image_hash}
    for patch_ in (
        ExecutionEnvironmentPatch(pip_packages=["pandas==2.2.3"]),
        ExecutionEnvironmentPatch(allow_install_scripts=True),
        ExecutionEnvironmentPatch(node_enabled=True),
        ExecutionEnvironmentPatch(npm_packages=["lodash"]),
    ):
        updated = await svc.update_execution_environment(admin, created.id, patch_)
        assert updated.image_hash not in seen
        assert updated.latest_build is not None and updated.latest_build.status == "queued"
        seen.add(updated.image_hash)
    # A tools-only save still rebuilds nothing.
    again = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(max_instances=3)
    )
    assert again.image_hash == updated.image_hash


# --- the REST API -------------------------------------------------------------------------


def _app(user, *, admin=True):
    app = create_app()

    async def _user():
        return user

    app.dependency_overrides[get_current_user] = _user
    if admin:
        app.dependency_overrides[get_admin_user] = _user
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_rest_422s_and_a_good_create(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        bad = await client.post(
            _BASE,
            json={
                "display_name": "Bad pip",
                "python_enabled": True,
                "pip_packages": ["ok", "evil @ http://x/y.whl"],
            },
        )
        assert bad.status_code == 422, bad.text
        assert bad.json()["detail"]["field"] == "pip_packages[1]"
        assert "evil @ http://x/y.whl" in bad.json()["detail"]["message"]

        boxless = await client.post(
            _BASE, json={"display_name": "No box", "npm_packages": ["lodash"]}
        )
        assert boxless.status_code == 422
        assert boxless.json()["detail"]["code"] == "node_disabled_with_packages"

        for field, value in (("pip_packages", ["a"] * 201), ("npm_packages", ["a"] * 201)):
            capped = await client.post(
                _BASE,
                json={
                    "display_name": f"Cap {field}",
                    "python_enabled": True,
                    "node_enabled": True,
                    field: value,
                },
            )
            assert capped.status_code == 422

        ok = await client.post(
            _BASE,
            json={
                "display_name": "Good",
                "python_enabled": True,
                "node_enabled": True,
                "pip_packages": ["pandas==2.2.3"],
                "npm_packages": ["@types/node@^20"],
            },
        )
        assert ok.status_code == 201, ok.text
        body = ok.json()
        assert body["pip_packages"] == ["pandas==2.2.3"]
        assert body["npm_packages"] == ["@types/node@^20"]
        assert body["allow_install_scripts"] is False
        assert body["installed"] is None

        patched = await client.patch(f"{_BASE}/{body['id']}", json={"node_enabled": False})
        assert patched.status_code == 422
        assert patched.json()["detail"]["field"] == "npm_packages"


# --- the build job --------------------------------------------------------------------------


async def test_the_runner_gets_the_definition_and_the_versions_are_stored(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(
            packages=["jq"],
            python_enabled=True,
            node_enabled=True,
            pip_packages=["pandas"],
            npm_packages=["lodash"],
        ),
    )
    runner = Runner()
    runner.installed = {
        "pip": [["numpy", "2.0.1"], ["pandas", "2.2.3"]],
        "npm": [["lodash", "4.17.21"]],
    }
    assert await _drain(runner) == 1
    [request] = runner.builds
    assert (request.python_enabled, request.node_enabled) == (True, True)
    assert request.pip_packages == ["pandas"] and request.npm_packages == ["lodash"]
    assert request.allow_install_scripts is False
    assert request.image_hash == created.image_hash

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "ready"
    assert [(p.name, p.version) for p in got.installed.pip] == [
        ("numpy", "2.0.1"),
        ("pandas", "2.2.3"),
    ]
    assert [(p.name, p.version) for p in got.installed.npm] == [("lodash", "4.17.21")]

    build = await builds.get_build(created.id, got.latest_build.id)
    assert build.python_enabled and build.pip_packages == ["pandas"]
    assert build.installed is not None and build.installed.npm[0].version == "4.17.21"
    row = (await db.execute(select(EnvironmentBuild))).scalars().one()
    assert row.installed == {
        "pip": [["numpy", "2.0.1"], ["pandas", "2.2.3"]],
        "npm": [["lodash", "4.17.21"]],
    }


async def test_a_definition_change_keeps_the_old_versions_until_its_build_finishes(db):
    """New sessions use the last succeeded build, and so do the
    versions shown, until the new build succeeds."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    runner = Runner()
    runner.installed = {"pip": [["pandas", "2.2.3"]], "npm": []}
    await _drain(runner)
    ready = await svc.get_execution_environment(created.id)
    assert ready.installed is not None and ready.using_previous_build is False

    changed = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(pip_packages=["pandas", "requests"])
    )
    assert changed.image_status == "building"
    assert changed.using_previous_build is True
    assert changed.active_build.id == ready.latest_build.id
    assert [p.name for p in changed.installed.pip] == ["pandas"]
    runner.installed = {"pip": [["pandas", "2.2.3"], ["requests", "2.32.3"]], "npm": []}
    await _drain(runner)
    got = await svc.get_execution_environment(created.id)
    assert {p.name for p in got.installed.pip} == {"pandas", "requests"}
    assert got.using_previous_build is False and got.active_build.id == got.latest_build.id


async def test_a_failed_install_stores_the_message_and_the_log_and_keeps_the_old_image(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    runner = Runner()
    runner.installed = {"pip": [["pandas", "2.2.3"]], "npm": []}
    await _drain(runner)

    await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(pip_packages=["pandas==3.1.0"])
    )
    runner.fail_with = (
        "pip: pandas==3.1.0: no matching version (wheels only: install scripts are off)"
    )
    await _drain(runner)

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "failed"
    assert got.latest_build.status == "failed"
    assert got.latest_build.error.startswith("pip: pandas==3.1.0: no matching version")
    build = await builds.get_build(created.id, got.latest_build.id)
    assert "No matching distribution found" in build.log_tail
    assert build.installed is None
    # The earlier image is neither removed nor forgotten: its build still names it.
    rows = (
        await db.execute(select(EnvironmentBuild).order_by(EnvironmentBuild.created_at))
    ).scalars()
    older, newest = list(rows)
    assert older.status == "succeeded" and older.image_removed_at is None
    assert newest.status == "failed"
    assert runner.removed == []


# --- what the model is told -----------------------------------------------------------------


async def test_runtime_listing_without_a_box_is_empty(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(packages=["jq"]))
    assert await builds.runtime_listing(created.id) == ""


async def test_runtime_listing_before_any_build_is_the_usage_line_only(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    text = await builds.runtime_listing(created.id)
    assert "run `python3 /work/file.py`" in text
    assert "packages installed" not in text


async def test_the_exec_description_in_a_real_turn_lists_runtimes_and_versions(db):
    runner = Runner()
    runner.installed = {
        "pip": [["numpy", "2.0.1"], ["pandas", "2.2.3"]],
        "npm": [["lodash", "4.17.21"]],
    }
    admin = await _admin(db)
    env = await svc.create_execution_environment(
        admin,
        _create(
            python_enabled=True,
            node_enabled=True,
            pip_packages=["pandas"],
            npm_packages=["lodash"],
        ),
    )
    plain = await svc.create_execution_environment(admin, _create(packages=["jq"]))
    await _drain(runner)

    user = await make_user(db)
    model_id = await ensure_model_id(db)
    persona = await make_persona(db, model_id=model_id)
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, env.id, None)
    conv = await make_conversation(db, user.id)

    async def turn(persona=persona) -> Any:
        model, seen = _script_model()

        async def _resolve(model_id, _db):
            return model

        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            use_runner(runner),
            session_owner(SessionOwner(conversation_id=conv.id)),
        ):
            await PersonaSubagent(persona.id, None).run(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="go",
                db=db,
            )
        await drain_pending_writes()
        return seen[0][1]

    info = await turn()
    exec_text = _description(info, "exec")
    assert (
        "Python 3 is available: write code to a file in /work and run `python3 /work/file.py`"
        in exec_text
    )
    assert "Python packages installed: pandas 2.2.3, numpy 2.0.1." in exec_text
    assert await builds.runtime_listing(env.id, usage=False) != await builds.runtime_listing(env.id)
    assert (
        "Node.js is available" in exec_text
        and "npm packages installed: lodash 4.17.21." in exec_text
    )
    # Only the one tool the model runs commands with carries it.
    assert "packages installed" not in _description(info, "read_file")

    # An environment with neither box adds nothing.
    other = await make_persona(db, model_id=model_id)
    await connect(db, user.id, other.id)
    await attach_server(db, other.id, plain.id, None)
    info = await turn(other)
    assert [t.name for t in info.function_tools if t.name == "exec"] == ["exec"]
    assert "is available" not in _description(info, "exec")
    assert await builds.runtime_listing(plain.id) == ""


async def test_without_exec_the_package_list_rides_on_read_file_without_usage_lines(db):
    """The how-to-run lines only make sense on `exec`."""
    runner = Runner()
    runner.installed = {"pip": [["pandas", "2.2.3"]], "npm": []}
    admin = await _admin(db)
    env = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"], exec_tool_enabled=False)
    )
    await _drain(runner)
    user = await make_user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, env.id, None)
    conv = await make_conversation(db, user.id)
    model, seen = _script_model()

    async def _resolve(model_id, _db):
        return model

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        use_runner(runner),
        session_owner(SessionOwner(conversation_id=conv.id)),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=user.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
        )
    await drain_pending_writes()
    info = seen[0][1]
    assert all(t.name != "exec" for t in info.function_tools)
    text = _description(info, "read_file")
    assert "Python packages installed: pandas 2.2.3." in text
    assert "is available" not in text and "python3 /work/file.py" not in text


def _script_model():
    from pydantic_ai.messages import ModelResponse, TextPart

    return _script(ModelResponse(parts=[TextPart("ok")]))


# --- the Admin Assistant --------------------------------------------------------------------


async def test_the_admin_tools_take_the_new_fields_through_the_confirm_gate(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    created = None
    try:
        ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
        tool = get_admin_tool("create_environment")
        assert tool is not None and tool.mutating is True
        args = {
            "display_name": f"Assistant {uuid.uuid4().hex[:6]}",
            "python_enabled": True,
            "pip_packages": ["pandas>=2,<3"],
        }

        async def _decline(_tool, _args):
            return False

        declined = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, confirm_cb=_decline)
        assert declined.status == "declined"

        refused = await run_admin_tool(
            tool,
            {**args, "pip_packages": ["pandas; rm -rf /"]},
            actor=actor,
            audit_ctx=ctx,
            confirmed=True,
        )
        assert refused.status == "error"
        assert "pip_packages[0]" in refused.error or "pandas; rm -rf /" in refused.error

        done = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, confirmed=True)
        assert done.status == "success", done.error
        created = done.payload
        assert created.python_enabled and created.pip_packages == ["pandas>=2,<3"]

        update = get_admin_tool("update_environment")
        patched = await run_admin_tool(
            update,
            {
                "environment_id": str(created.id),
                "node_enabled": True,
                "npm_packages": ["lodash"],
                "allow_install_scripts": True,
            },
            actor=actor,
            audit_ctx=ctx,
            confirmed=True,
        )
        assert patched.status == "success", patched.error
        assert patched.payload.npm_packages == ["lodash"]
        assert patched.payload.allow_install_scripts is True
        assert patched.payload.pip_packages == ["pandas>=2,<3"]  # untouched

        # The audit rows are written by background tasks.
        pending = asyncio.all_tasks() - before - {asyncio.current_task()}
        await asyncio.gather(*pending)
        async with session_factory() as s:
            rows = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.admin_user_id == user.id,
                            AdminAction.action_type
                            == AdminActionType.EXECUTION_ENVIRONMENT_UPDATED.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
        [row] = rows
        assert row.confirmed_payload["allow_install_scripts"] is True
        assert row.confirmed_payload["npm_packages"] == ["lodash"]
        assert "build_id" in row.confirmed_payload
    finally:
        if created is not None:
            await svc.delete_execution_environment(actor, created.id)
        await asyncio.gather(*(asyncio.all_tasks() - before - {asyncio.current_task()}))


# --- a failed or running build falls back to the last succeeded image ------------


class World:
    """One environment with a succeeded first build, a user, a persona and a
    conversation, driven through the real dispatch."""


async def _world(db, runner: Runner, **env_values: Any) -> World:
    w = World()
    w.runner = runner
    admin = await _admin(db)
    w.admin = admin
    values = {
        "python_enabled": True,
        "pip_packages": ["pandas"],
        "packages": ["jq"],
        **env_values,
    }
    w.env = await svc.create_execution_environment(admin, _create(**values))
    runner.installed = {"pip": [["pandas", "2.2.3"]], "npm": []}
    await _drain(runner)
    w.first = await svc.get_execution_environment(w.env.id)
    w.user = await make_user(db)
    w.persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, w.user.id, w.persona.id)
    await attach_server(db, w.persona.id, w.env.id, None)
    w.conv = await make_conversation(db, w.user.id)
    return w


async def _session_start(db, w: World) -> dict:
    from backend.environments import dispatch

    with session_owner(SessionOwner(conversation_id=w.conv.id)), use_runner(w.runner):
        return await dispatch.dispatch_environment_tool(
            w.env.id,
            "session_start",
            {},
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            seq_ref=[0],
            persona_id=w.persona.id,
        )


async def _sessions(db):
    from backend.db.models.environments import EnvironmentSession

    return list((await db.execute(select(EnvironmentSession))).scalars())


async def _fail_next_build(db, w: World, patch: ExecutionEnvironmentPatch) -> None:
    w.runner.fail_with = "boom"
    await svc.update_execution_environment(w.admin, w.env.id, patch)
    await _drain(w.runner)
    w.runner.fail_with = None
    got = await svc.get_execution_environment(w.env.id)
    assert got.image_status == "failed"


async def _assert_on_the_first_build(db, w: World) -> None:
    result = await _session_start(db, w)
    assert result is not None
    [session_row] = await _sessions(db)
    assert session_row.definition_hash == w.first.image_hash
    created = w.runner.created[-1]
    assert created.definition_hash == w.first.image_hash
    text = await builds.runtime_listing(w.env.id)
    assert "Python packages installed: pandas 2.2.3." in text


async def test_a_failed_apt_only_change_still_starts_sessions_on_the_old_image(db):
    w = await _world(db, Runner())
    await _fail_next_build(db, w, ExecutionEnvironmentPatch(packages=["jq", "curl"]))
    after = await svc.get_execution_environment(w.env.id)
    assert after.image_hash != w.first.image_hash
    assert after.using_previous_build is True
    assert after.active_build.id == w.first.latest_build.id
    await _assert_on_the_first_build(db, w)


async def test_a_failed_pip_change_still_starts_sessions_on_the_old_image(db):
    w = await _world(db, Runner())
    await _fail_next_build(db, w, ExecutionEnvironmentPatch(pip_packages=["pandas==3.1.0"]))
    # The listing follows the build used, not the newest (failed) definition.
    assert "pandas==3.1.0" not in await builds.runtime_listing(w.env.id)
    await _assert_on_the_first_build(db, w)


async def test_a_base_image_or_npm_change_falls_back_the_same_way(db):
    """Generic: nothing about the rule depends on which list changed."""
    w = await _world(db, Runner())
    await _fail_next_build(
        db, w, ExecutionEnvironmentPatch(base_image="debian:bookworm-slim", node_enabled=True)
    )
    await _assert_on_the_first_build(db, w)


async def test_a_build_still_running_does_not_hold_up_sessions(db):
    w = await _world(db, Runner())
    await svc.update_execution_environment(
        w.admin, w.env.id, ExecutionEnvironmentPatch(pip_packages=["pandas", "requests"])
    )
    got = await svc.get_execution_environment(w.env.id)
    assert got.image_status == "building" and got.using_previous_build is True
    # Nothing is built for the session: it starts on the ready image at once.
    builds_before = len(w.runner.builds)
    await _assert_on_the_first_build(db, w)
    assert len(w.runner.builds) == builds_before


async def test_without_any_succeeded_build_the_session_is_refused(db):
    w = World()
    w.runner = Runner()
    w.runner.fail_with = "boom"
    admin = await _admin(db)
    w.env = await svc.create_execution_environment(
        admin, _create(python_enabled=True, pip_packages=["pandas"])
    )
    await _drain(w.runner)
    w.user = await make_user(db)
    w.persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, w.user.id, w.persona.id)
    await attach_server(db, w.persona.id, w.env.id, None)
    w.conv = await make_conversation(db, w.user.id)
    got = await svc.get_execution_environment(w.env.id)
    assert got.using_previous_build is False and got.active_build is None
    from pydantic_ai.exceptions import ModelRetry

    with pytest.raises(ModelRetry, match="could not be started: The image build failed"):
        await _session_start(db, w)
    assert w.runner.created == []


async def test_the_new_build_is_used_as_soon_as_it_succeeds(db):
    w = await _world(db, Runner())
    await _fail_next_build(db, w, ExecutionEnvironmentPatch(pip_packages=["pandas", "requests"]))
    await builds.request_build(w.admin, w.env.id)
    w.runner.installed = {"pip": [["pandas", "2.2.3"], ["requests", "2.32.3"]], "npm": []}
    await _drain(w.runner)
    got = await svc.get_execution_environment(w.env.id)
    assert got.image_status == "ready" and got.using_previous_build is False
    await _session_start(db, w)
    [row] = await _sessions(db)
    assert row.definition_hash == got.image_hash != w.first.image_hash
    assert "requests 2.32.3" in await builds.runtime_listing(w.env.id)


async def test_the_fallback_image_is_protected_from_the_prune_while_a_newer_build_is_open(db):
    w = await _world(db, Runner())
    first_tag = image_tag(str(w.env.id), w.first.image_hash)
    # Ready and current: nothing to protect (the age prune applies as before).
    assert await builds.protected_image_tags() == []
    await _fail_next_build(db, w, ExecutionEnvironmentPatch(packages=["jq", "curl"]))
    assert first_tag in await builds.protected_image_tags()
    await orchestrator.reconcile_images(lambda *_: w.runner, runner_ids=[None])
    assert first_tag in w.runner.protected
    # A running rebuild of the ready hash protects it too; a settled one does not.
    await builds.request_build(w.admin, w.env.id)
    await _drain(w.runner)
    got = await svc.get_execution_environment(w.env.id)
    assert got.image_status == "ready"
    assert await builds.protected_image_tags() == []
