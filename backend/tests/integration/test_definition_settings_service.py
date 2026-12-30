"""Definition settings on a code service: what ``context`` carries, what refuses a call.

The database, the services and the dispatch are real; the sandbox runner is the in-memory
``ServiceRunner``. Covered: an unset setting is its default and an ordinary value reaches the shim
typed as ``context.settings``; a change reaches the next call; a declared secret setting is
``context.secrets["NAME"]`` and never in ``settings``; a required setting that is not set refuses
the call before the runner is asked; a secret in the output is scrubbed; no secret value is in the
settings view, an audit row or a trace row; the settings' checks (422 per case).
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ServiceContainerEndReason,
)
from backend.db.models.governance import AgentTraceEvent
from backend.sandbox_runner.schemas import CallResponse
from backend.schemas.definition_settings import SettingsPatch
from backend.schemas.tool_services import ServicePatch
from backend.services import definition_settings as settings_svc
from backend.services import tool_services as svc
from backend.services.errors import ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    finish_revision,
    make_service_world,
    use_service_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "svc-key-correct-horse-77"

SETTINGS = [
    {
        "name": "MAX_RESULTS",
        "label": "Maximum results",
        "type": "integer",
        "default": 20,
        "min": 1,
        "max": 100,
    },
    {"name": "SAFE", "label": "Safe search", "type": "boolean", "default": True},
    {"name": "REGIONS", "label": "Regions", "type": "list", "default": ["eu"]},
    {"name": "API_KEY", "label": "API key", "type": "secret", "required": True},
]


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    """The admin-action writers run on their own connection and cannot see this test's
    uncommitted users; the audit rows are covered by the workspace test."""
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.definition_settings.write_admin_action"),
        patch("backend.services.environment_secrets.write_admin_action"),
        patch("backend.services.service_secrets.write_admin_action"),
    ):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def context_of(runner: ServiceRunner, index: int = -1) -> dict[str, Any]:
    return runner.payloads()[index]["context"]


async def world(db, runner, settings=SETTINGS, **extra):
    return await make_service_world(db, runner, settings=settings, **extra)


@pytest.mark.asyncio
async def test_an_unset_setting_is_its_default_and_arrives_typed(db, runner):
    w = await world(db, runner)
    await settings_svc.set_secret(w.admin, w.service.id, "API_KEY", TOKEN, kind="service")
    await drive(w, db, {"q": "x"})
    context = context_of(runner)
    assert context["settings"] == {"MAX_RESULTS": 20, "SAFE": True, "REGIONS": ["eu"]}
    assert context["secrets"]["API_KEY"] == TOKEN
    assert "API_KEY" not in context["settings"]


@pytest.mark.asyncio
async def test_a_changed_value_reaches_the_next_call(db, runner):
    w = await world(db, runner)
    await settings_svc.set_secret(w.admin, w.service.id, "API_KEY", TOKEN, kind="service")
    await drive(w, db, {"q": "one"})
    await settings_svc.update_settings(
        w.admin, w.service.id, SettingsPatch(values={"MAX_RESULTS": 50, "SAFE": False})
    )
    await drive(w, db, {"q": "two"})
    assert [p["context"]["settings"]["MAX_RESULTS"] for p in runner.payloads()] == [20, 50]
    assert context_of(runner)["settings"]["SAFE"] is False
    # Back to the default: the row goes, the value is the declared one again.
    await settings_svc.update_settings(
        w.admin, w.service.id, SettingsPatch(values={"MAX_RESULTS": None})
    )
    await drive(w, db, {"q": "three"})
    assert context_of(runner)["settings"]["MAX_RESULTS"] == 20


@pytest.mark.asyncio
async def test_a_required_setting_that_is_not_set_refuses_the_call_before_the_runner(db, runner):
    w = await world(db, runner)
    audit_event_id = uuid.uuid4()
    with pytest.raises(ModelRetry) as raised:
        await drive(w, db, {"q": "x"}, audit_event_id=audit_event_id)
    assert "needs an administrator to set «API key» in Studio" in str(raised.value)
    assert runner.requests == []
    await drain_pending_writes()
    rows = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    refusal = [r for r in rows if r.event_type == "service_call"]
    assert refusal and refusal[0].payload["outcome"] == "refused"
    assert await settings_svc.needs_setup_ids([w.service.id]) == {w.service.id}


@pytest.mark.asyncio
async def test_a_secret_setting_the_service_echoes_is_scrubbed_and_never_stored(db, runner):
    w = await world(db, runner)
    await settings_svc.set_secret(w.admin, w.service.id, "API_KEY", TOKEN, kind="service")
    runner.call_handler = lambda request: CallResponse(
        outcome="completed",
        exit_code=1,
        stdout=json.dumps(
            {"ok": False, "kind": "tool_error", "message": f"bad {TOKEN}", "logs": [TOKEN]}
        ),
        stderr=f"stderr has {TOKEN}",
        duration_seconds=0.1,
    )
    audit_event_id = uuid.uuid4()
    with pytest.raises(ModelRetry) as raised:
        await drive(w, db, {"q": "x"}, audit_event_id=audit_event_id)
    assert TOKEN not in str(raised.value)
    assert "bad" in str(raised.value)  # the failure itself reached the model
    await drain_pending_writes()
    rows = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    assert TOKEN not in json.dumps([r.payload for r in rows], default=str)
    view = await settings_svc.get_settings(w.service.id, "service")
    assert TOKEN not in view.model_dump_json()


@pytest.mark.asyncio
async def test_values_are_checked_against_the_declaration(db, runner):
    w = await world(db, runner)
    for values, code in (
        ({"MAX_RESULTS": 101}, "setting_value_invalid"),
        ({"MAX_RESULTS": "many"}, "setting_value_invalid"),
        ({"NOPE": 1}, "setting_unknown"),
        ({"API_KEY": TOKEN}, "setting_is_secret"),
    ):
        with pytest.raises(ValidationError) as caught:
            await settings_svc.update_settings(w.admin, w.service.id, SettingsPatch(values=values))
        assert caught.value.detail["code"] == code
        assert TOKEN not in str(caught.value)
    with pytest.raises(ValidationError) as caught:
        await settings_svc.set_secret(w.admin, w.service.id, "MAX_RESULTS", TOKEN, kind="service")
    assert caught.value.detail["code"] == "setting_not_secret"


# --- daemons --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_daemon_gets_the_ordinary_settings_and_never_a_secret(db, runner):
    daemon = {
        "name": "searxng",
        "command": ["run.sh"],
        "ready": {"port": 8888},
        "env": {"OWN": "1"},
    }
    w = await world(db, runner, daemons=[daemon])
    await settings_svc.set_secret(w.admin, w.service.id, "API_KEY", TOKEN, kind="service")
    await settings_svc.update_settings(
        w.admin, w.service.id, SettingsPatch(values={"MAX_RESULTS": 50})
    )
    await drive(w, db, {"q": "x"})
    [started] = runner.created[0].service.daemons
    assert started.env == {
        "OWN": "1",
        "COLLHIVE_SETTING_MAX_RESULTS": "50",
        "COLLHIVE_SETTING_SAFE": "true",
        "COLLHIVE_SETTING_REGIONS": '["eu"]',
    }
    assert TOKEN not in json.dumps([d.model_dump() for d in runner.created[0].service.daemons])
    assert "COLLHIVE_SETTING_API_KEY" not in started.env
    view = await settings_svc.get_settings(w.service.id, "service")
    assert view.has_daemons is True


@pytest.mark.asyncio
async def test_a_changed_setting_reaches_the_daemon_when_its_container_next_starts(db, runner):
    daemon = {"name": "searxng", "command": ["run.sh"], "ready": {"port": 8888}}
    w = await world(db, runner, daemons=[daemon])
    await settings_svc.set_secret(w.admin, w.service.id, "API_KEY", TOKEN, kind="service")
    await drive(w, db, {"q": "one"})
    await settings_svc.update_settings(
        w.admin, w.service.id, SettingsPatch(values={"MAX_RESULTS": 7})
    )
    await drive(w, db, {"q": "two"})
    assert len(runner.created) == 1  # the running container keeps what it started with
    assert runner.created[0].service.daemons[0].env["COLLHIVE_SETTING_MAX_RESULTS"] == "20"
    from backend.services import service_containers as containers

    await containers.end_service_containers(
        w.service.id, reason=ServiceContainerEndReason.FORCE_STOPPED
    )
    await drive(w, db, {"q": "three"})
    assert runner.created[1].service.daemons[0].env["COLLHIVE_SETTING_MAX_RESULTS"] == "7"


@pytest.mark.asyncio
async def test_a_service_without_daemons_or_settings_sends_its_daemons_unchanged(db, runner):
    w = await make_service_world(db, runner)
    await drive(w, db, {"q": "x"})
    assert runner.created[0].service.daemons is None


# --- a draft edit never touches what the published version uses ----------------------------


MODE = {
    "name": "MODE",
    "label": "Mode",
    "type": "choice",
    "default": "a",
    "choices": ["a", "b", "c"],
}
NARROWED = {**MODE, "choices": ["a", "b"]}
NEW_REQUIRED = {
    "name": "ENDPOINT",
    "label": "Endpoint",
    "type": "text",
    "default": "",
    "required": True,
}


async def _publish_the_draft(w, db, settings):
    draft = await svc.get_service(w.service.id)
    revision = await finish_revision(
        db,
        w.service.id,
        source=draft.source,
        image_hash=w.revision.image_hash,
        tools=[w.revision.tools[0]],
        minutes=5,
        settings=settings,
    )
    await svc.publish_revision(w.admin, w.service.id, revision.id)


@pytest.mark.asyncio
async def test_a_draft_that_narrows_a_setting_leaves_the_published_value_in_use(db, runner):
    w = await world(db, runner, settings=[MODE])
    await settings_svc.update_settings(w.admin, w.service.id, SettingsPatch(values={"MODE": "c"}))
    await svc.update_service(w.admin, w.service.id, ServicePatch(settings=[NARROWED]))
    shown = await settings_svc.get_settings(w.service.id)
    assert [(v.declaration.name, v.value) for v in shown.settings] == [("MODE", "c")]
    assert shown.notices == [] and shown.draft_settings == []
    await drive(w, db, {"q": "x"})
    assert context_of(runner)["settings"] == {"MODE": "c"}


@pytest.mark.asyncio
async def test_a_setting_only_the_draft_declares_can_be_set_before_it_is_published(db, runner):
    w = await world(db, runner, settings=[MODE])
    await svc.update_service(w.admin, w.service.id, ServicePatch(settings=[MODE, NEW_REQUIRED]))
    shown = await settings_svc.get_settings(w.service.id)
    assert [v.declaration.name for v in shown.settings] == ["MODE"]
    assert [v.declaration.name for v in shown.draft_settings] == ["ENDPOINT"]
    assert shown.needs_setup == []  # follows the published version
    await settings_svc.update_settings(
        w.admin, w.service.id, SettingsPatch(values={"ENDPOINT": "https://x.example"})
    )
    shown = await settings_svc.get_settings(w.service.id)
    assert shown.draft_settings[0].value == "https://x.example"
    # A name neither declares is still refused.
    with pytest.raises(ValidationError) as caught:
        await settings_svc.update_settings(w.admin, w.service.id, SettingsPatch(values={"NOPE": 1}))
    assert caught.value.detail["code"] == "setting_unknown"
    # Employees' calls ignore it until the draft is published.
    await drive(w, db, {"q": "x"})
    assert context_of(runner)["settings"] == {"MODE": "a"}
    await _publish_the_draft(w, db, [MODE, NEW_REQUIRED])
    await drive(w, db, {"q": "y"})
    assert context_of(runner)["settings"] == {"MODE": "a", "ENDPOINT": "https://x.example"}


@pytest.mark.asyncio
async def test_publishing_resets_a_value_the_new_version_no_longer_accepts(db, runner):
    w = await world(db, runner, settings=[MODE])
    await settings_svc.update_settings(w.admin, w.service.id, SettingsPatch(values={"MODE": "c"}))
    await svc.update_service(w.admin, w.service.id, ServicePatch(settings=[NARROWED]))
    await _publish_the_draft(w, db, [NARROWED])
    shown = await settings_svc.get_settings(w.service.id)
    assert shown.settings[0].value == "a"
    assert [n.name for n in shown.notices] == ["MODE"]
    await drive(w, db, {"q": "x"})
    assert context_of(runner)["settings"] == {"MODE": "a"}
