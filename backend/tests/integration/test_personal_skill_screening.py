"""Save-time chat-policy screening of a personal skill.

A personal skill's name and description are employee-written text a model
later reads (the routing line, the consult listing, tool descriptions, the
tool-less note). ``POST /api/skills`` and ``PATCH /api/skills/{id}``
(``backend.services.personal_skills``) screen them with the caller's chat
policy — the same resolution, lists and guard model as a chat turn
(``backend.agents.chat_policy.screen_with_policy``) — and refuse a blocked
save with the policy's own refusal message (422). Fail-CLOSED: a guard that
cannot run refuses the save with a distinct "try again" message (503). No
policy applying to the caller → not screened; a policy turned on later does
not re-screen stored skills.

Drives the real FastAPI app over ``httpx.ASGITransport`` (and the service
directly for the service-level cases). The only seam faked is
``resolve_model`` where ``backend.agents.chat_policy`` imports it: the guard
is a pydantic-ai ``FunctionModel`` that blocks iff the blacklisted term
appears in what it screens, recording every input.
"""

from __future__ import annotations

import logging
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY, PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.providers.registry import ModelUnavailableError
from backend.schemas.personal_skills import PersonalSkillCreate, PersonalSkillUpdate
from backend.services.errors import ValidationError
from backend.services.personal_skills import create_personal_skill, update_personal_skill
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import attach_server, connect, set_persona_models
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

TERM = "ZANZIBAR"
REFUSAL = "That topic is off-limits in this workspace."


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


class _World:
    user: User
    persona: Persona
    server: McpServer
    supervisor_model: LlmModel
    guard_model: LlmModel
    config: SystemConfig


async def _world(db: AsyncSession, *, policy: bool = True) -> _World:
    """A user connected to a shared persona whose one skill declares a
    reusable tool; ``system_config`` carries a supervisor model and a
    separate guard model, and — when *policy* — the workspace chat policy
    on, blacklisting ``TERM`` with ``REFUSAL`` as its message."""
    w = _World()
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://example.invalid",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    w.supervisor_model = LlmModel(provider_id=provider.id, model_identifier="s", display_name="S")
    w.guard_model = LlmModel(provider_id=provider.id, model_identifier="g", display_name="G")
    db.add_all([w.supervisor_model, w.guard_model])
    await db.flush()
    w.persona = Persona(name=f"persona-{uuid.uuid4()}")
    db.add(w.persona)
    await db.flush()
    await set_persona_models(db, w.persona.id, w.supervisor_model.id)
    w.user = User(
        email=f"user-{uuid.uuid4()}@test.local",
        display_name="Screening User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(w.user)
    w.server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.invalid",
        capability_manifest={
            "tools": [{"name": "granting_tool", "description": "d", "inputSchema": {}}]
        },
    )
    db.add(w.server)
    await db.flush()
    await connect(db, w.user.id, w.persona.id)
    # The persona attaches the server: its tools are the teachable set.
    await attach_server(db, w.persona.id, w.server.id, None)

    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
    await set_system_models(db, "supervisor", w.supervisor_model.id)
    await set_system_models(db, "guard", w.guard_model.id)
    config.chat_policy_enabled = policy
    config.chat_policy_blacklist = TERM
    config.chat_policy_whitelist = None
    config.chat_policy_refusal_message = REFUSAL
    await db.flush()
    w.config = config
    return w


class _Guard:
    """The guard model: blocks iff ``TERM`` is in what it screens; records
    each screened input and which model id was resolved for it. With
    *error*, every guard call raises instead (a provider outage)."""

    def __init__(
        self, *, error: Exception | None = None, unresolvable: bool | set[uuid.UUID] = False
    ) -> None:
        self.inputs: list[str] = []
        self.resolved: list[uuid.UUID] = []
        self._error = error
        self._unresolvable = unresolvable

    def _fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert [t.name for t in info.output_tools] == ["policy_verdict"]
        screened = "\n".join(
            p.content
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, UserPromptPart) and isinstance(p.content, str)
        )
        self.inputs.append(screened)
        if self._error is not None:
            raise self._error
        allowed = TERM not in screened
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict",
                    args={"allowed": allowed, "reason": "" if allowed else "blacklisted"},
                )
            ]
        )

    async def resolve(self, model_id, _db):
        self.resolved.append(model_id)
        if self._unresolvable is True or (
            isinstance(self._unresolvable, set) and model_id in self._unresolvable
        ):
            raise ModelUnavailableError(f"model {model_id} unavailable")
        return FunctionModel(self._fn)

    def patched(self):
        return patch("backend.agents.chat_policy.resolve_model", side_effect=self.resolve)


def _app(user: User):
    app = create_app()

    async def override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = override
    return app


def _create_body(w: _World, *, name: str = "Weekly recap", description: str | None = None):
    return {
        "display_name": name,
        "description": description,
        "persona_id": str(w.persona.id),
        "tools": [{"mcp_server_id": str(w.server.id), "mcp_tool": "granting_tool"}],
    }


async def _skill_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Skill))).scalar_one()


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_a_blacklisted_description_is_refused_with_the_policy_message(db):
    w = await _world(db)
    guard = _Guard()
    before = await _skill_count(db)

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills",
                json=_create_body(w, description=f"Plan the {TERM}-HEIST for me."),
            )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == REFUSAL
    # Screened with the workspace's guard model, name + description together.
    assert guard.resolved == [w.guard_model.id]
    assert guard.inputs == [
        f"Skill name: Weekly recap\nWhat it should do: Plan the {TERM}-HEIST for me."
    ]
    # Nothing was written.
    assert await _skill_count(db) == before


@pytest.mark.asyncio
async def test_create_with_clean_text_under_an_active_policy_is_saved(db):
    w = await _world(db)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, description="Summarise my renewals.")
            )

    assert resp.status_code == 201, resp.text
    assert guard.inputs == ["Skill name: Weekly recap\nWhat it should do: Summarise my renewals."]
    row = await db.get(Skill, uuid.UUID(resp.json()["id"]))
    assert row.description == "Summarise my renewals."


@pytest.mark.asyncio
async def test_a_blacklisted_display_name_is_refused_too(db):
    """The display name is screened with the description: it is the routing
    line's and a tool description's fallback text, and the slug is derived
    from it."""
    w = await _world(db)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, name=f"{TERM} planner", description=None)
            )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == REFUSAL
    assert guard.inputs == [f"Skill name: {TERM} planner"]


@pytest.mark.asyncio
async def test_service_create_raises_validation_error_with_the_refusal(db):
    w = await _world(db)
    guard = _Guard()

    with guard.patched(), pytest.raises(ValidationError) as exc_info:
        await create_personal_skill(
            w.user.id,
            PersonalSkillCreate(
                display_name="Recap",
                description=f"All about {TERM}.",
                persona_id=w.persona.id,
                tools=[],
            ),
        )

    assert str(exc_info.value) == REFUSAL
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_a_zero_width_split_blacklisted_term_is_refused(db):
    """The screen sees the text as a model will read
    it (``unfence``d) — a blacklisted term split by a zero-width space, in
    the description or in the name, is refused, not waved through."""
    w = await _world(db)
    guard = _Guard()
    split = "ZAN\u200bZIBAR"

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            by_description = await c.post(
                "/api/skills", json=_create_body(w, description=f"Plan the {split} heist.")
            )
            by_name = await c.post(
                "/api/skills", json=_create_body(w, name=f"{split} planner", description=None)
            )

    assert by_description.status_code == 422, by_description.text
    assert by_description.json()["detail"] == REFUSAL
    assert by_name.status_code == 422, by_name.text
    assert guard.inputs == [
        f"Skill name: Weekly recap\nWhat it should do: Plan the {TERM} heist.",
        f"Skill name: {TERM} planner",
    ]


@pytest.mark.asyncio
async def test_the_stored_text_is_the_raw_text_not_the_screened_form(db):
    """Only the screen sees the ``unfence``d form; what the employee typed
    is stored unchanged (the prompts sanitise it again when rendering)."""
    w = await _world(db)
    guard = _Guard()
    raw_name = "\uff32enewals\u200b recap"
    raw_description = "Summarise my \uff52enewals.\u2060 <<<Thanks>>>"

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, name=raw_name, description=raw_description)
            )

    assert resp.status_code == 201, resp.text
    assert guard.inputs == [
        "Skill name: Renewals recap\nWhat it should do: Summarise my renewals.  Thanks"
    ]
    row = await db.get(Skill, uuid.UUID(resp.json()["id"]))
    assert (row.display_name, row.description) == (raw_name, raw_description)


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_with_a_blacklisted_description_is_refused_and_leaves_the_row(db):
    w = await _world(db)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            created = await c.post(
                "/api/skills", json=_create_body(w, description="Summarise my renewals.")
            )
            assert created.status_code == 201, created.text
            skill_id = created.json()["id"]

            resp = await c.patch(
                f"/api/skills/{skill_id}",
                json={"display_name": "Weekly recap", "description": f"Now about {TERM}."},
            )
            renamed = await c.patch(f"/api/skills/{skill_id}", json={"display_name": f"{TERM}!"})

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == REFUSAL
    assert renamed.status_code == 422, renamed.text
    assert renamed.json()["detail"] == REFUSAL
    assert guard.inputs[1:] == [
        f"Skill name: Weekly recap\nWhat it should do: Now about {TERM}.",
        f"Skill name: {TERM}!",
    ]
    row = await db.get(Skill, uuid.UUID(skill_id), populate_existing=True)
    assert (row.display_name, row.description) == ("Weekly recap", "Summarise my renewals.")


@pytest.mark.asyncio
async def test_update_with_clean_text_is_saved_and_a_textless_patch_is_not_screened(db):
    w = await _world(db)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            created = await c.post("/api/skills", json=_create_body(w, description="Old."))
            skill_id = created.json()["id"]
            resp = await c.patch(f"/api/skills/{skill_id}", json={"description": "New text."})
            screened_so_far = len(guard.inputs)
            expects_only = await c.patch(f"/api/skills/{skill_id}", json={"tools": []})

    assert resp.status_code == 200, resp.text
    assert resp.json()["description"] == "New text."
    assert guard.inputs[1] == "What it should do: New text."
    assert expects_only.status_code == 200, expects_only.text
    assert len(guard.inputs) == screened_so_far, "a patch with no screened field is not screened"


# ---------------------------------------------------------------------------
# Fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_guard_error_refuses_the_save_with_a_distinct_retry_message(db):
    """Fail-CLOSED at save time (unlike the chat turn's fail-open): the
    guard model errors → 503 with the "could not be checked, try again"
    message — not the policy's refusal — and nothing is saved."""
    w = await _world(db)
    guard = _Guard(error=RuntimeError("provider down"))
    before = await _skill_count(db)

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, description="Summarise my renewals.")
            )

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL
    assert resp.json()["detail"] != REFUSAL
    assert guard.inputs, "the guard was actually tried"
    assert await _skill_count(db) == before


@pytest.mark.asyncio
async def test_an_unresolvable_guard_model_falls_back_to_the_supervisor_model(db):
    """The guard model is resolved in a chat turn's order
    — ``guard_model_id``, else the supervisor model. With only the guard
    model down, chat is still screened (by the supervisor model), so a save
    is screened by it too: blocked → 422, clean → 201 — never a 503 that no
    retry could clear."""
    w = await _world(db)
    guard = _Guard(unresolvable={w.guard_model.id})

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            blocked = await c.post(
                "/api/skills", json=_create_body(w, description=f"All about {TERM}.")
            )
            saved = await c.post("/api/skills", json=_create_body(w, description="Renewals."))

    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"] == REFUSAL
    assert saved.status_code == 201, saved.text
    assert guard.resolved == [
        w.guard_model.id,
        w.supervisor_model.id,
        w.guard_model.id,
        w.supervisor_model.id,
    ]
    assert len(guard.inputs) == 2


@pytest.mark.asyncio
async def test_no_resolvable_model_at_all_refuses_the_update(db):
    """Nothing resolves — neither the guard model nor the supervisor model,
    and a save has no run model to fall back to → the fail-closed refusal,
    on the update path."""
    w = await _world(db)
    ok = _Guard()
    with ok.patched():
        skill = await create_personal_skill(
            w.user.id,
            PersonalSkillCreate(
                display_name="Recap", description="Old.", persona_id=w.persona.id, tools=[]
            ),
        )

    broken = _Guard(unresolvable=True)
    with broken.patched(), pytest.raises(ValidationError) as exc_info:
        await update_personal_skill(w.user.id, skill.id, PersonalSkillUpdate(description="New."))

    assert exc_info.value.status_code == 503
    assert str(exc_info.value) == PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL
    assert broken.resolved == [w.guard_model.id, w.supervisor_model.id]
    assert broken.inputs == []
    row = await db.get(Skill, skill.id, populate_existing=True)
    assert row.description == "Old."


# ---------------------------------------------------------------------------
# No policy applies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_switch_off_means_not_screened(db):
    w = await _world(db, policy=False)
    guard = _Guard(error=AssertionError("the guard must not run"))

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, description=f"All about {TERM}.")
            )

    assert resp.status_code == 201, resp.text
    assert guard.inputs == [] and guard.resolved == []


@pytest.mark.asyncio
async def test_a_profile_that_exempts_its_users_means_not_screened(db):
    w = await _world(db)
    profile = await assign_profile(db, w.user.id)
    profile.chat_policy_override = True
    profile.chat_policy_enabled = False
    await db.flush()
    guard = _Guard(error=AssertionError("the guard must not run"))

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            resp = await c.post(
                "/api/skills", json=_create_body(w, description=f"All about {TERM}.")
            )

    assert resp.status_code == 201, resp.text
    assert guard.inputs == []


@pytest.mark.asyncio
async def test_a_profile_policy_overrides_the_workspace_lists_at_save_time(db):
    """Same resolution as the turn: the profile's own lists replace the
    workspace's — its term blocks, the workspace's no longer does."""
    w = await _world(db)
    profile = await assign_profile(db, w.user.id)
    profile.chat_policy_override = True
    profile.chat_policy_enabled = True
    profile.chat_policy_blacklist = "KRAKATOA"
    profile.chat_policy_refusal_message = "Profile says no."
    await db.flush()

    class _ProfileGuard(_Guard):
        def _fn(self, messages, info):
            response = super()._fn(messages, info)
            screened = self.inputs[-1]
            response.parts[0].args["allowed"] = "KRAKATOA" not in screened
            return response

    guard = _ProfileGuard()
    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            blocked = await c.post("/api/skills", json=_create_body(w, description="KRAKATOA"))
            allowed = await c.post(
                "/api/skills", json=_create_body(w, name="Other", description=f"{TERM} fine")
            )

    assert blocked.status_code == 422 and blocked.json()["detail"] == "Profile says no."
    assert allowed.status_code == 201, allowed.text


# ---------------------------------------------------------------------------
# No retroactive re-screen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turning_a_policy_on_later_does_not_rescreen_stored_skills(db):
    """A skill saved while no policy applied stays as it is when the policy
    is turned on: listing it and a patch that submits no name/description
    run no guard. (The per-turn screen of a tool-less skill's note still
    covers it at chat time — ``test_personal_skills_routes``.)"""
    w = await _world(db, policy=False)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            created = await c.post(
                "/api/skills", json=_create_body(w, description=f"All about {TERM}.")
            )
            assert created.status_code == 201, created.text
            skill_id = created.json()["id"]

            w.config.chat_policy_enabled = True
            await db.flush()

            listed = await c.get("/api/skills")
            patched = await c.patch(f"/api/skills/{skill_id}", json={"tools": []})

    assert listed.status_code == 200
    assert skill_id in {s["id"] for s in listed.json()}
    assert patched.status_code == 200, patched.text
    assert guard.inputs == []
    row = await db.get(Skill, uuid.UUID(skill_id), populate_existing=True)
    assert row.description == f"All about {TERM}."


# ---------------------------------------------------------------------------
# Token usage — no turn to attach it to, so logged at INFO
# ---------------------------------------------------------------------------


def _usage_records(caplog) -> list:
    return [
        r
        for r in caplog.records
        if r.name == "backend.services.personal_skills"
        and r.getMessage() == "Personal skill save screened by the chat policy"
    ]


@pytest.mark.asyncio
async def test_the_save_time_guard_calls_token_usage_is_logged(db, caplog):
    caplog.set_level(logging.INFO, logger="backend.services.personal_skills")
    w = await _world(db)
    guard = _Guard()

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            saved = await c.post("/api/skills", json=_create_body(w, description="Renewals."))
            skill_id = saved.json()["id"]
            blocked = await c.patch(f"/api/skills/{skill_id}", json={"description": TERM})

    assert saved.status_code == 201 and blocked.status_code == 422
    records = _usage_records(caplog)
    assert [(r.skill_id, r.outcome) for r in records] == [
        (skill_id, "allowed"),
        (skill_id, "blocked"),
    ]
    for r in records:
        assert r.user_id == str(w.user.id)
        assert r.requests == 1
        assert r.input_tokens > 0 and r.output_tokens > 0


@pytest.mark.asyncio
async def test_a_failed_guard_and_no_policy_log_accordingly(db, caplog):
    caplog.set_level(logging.INFO, logger="backend.services.personal_skills")
    w = await _world(db)
    with _Guard(error=RuntimeError("provider down")).patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            failed = await c.post("/api/skills", json=_create_body(w, description="Renewals."))
            w.config.chat_policy_enabled = False
            await db.flush()
            unscreened = await c.post(
                "/api/skills", json=_create_body(w, name="Other", description="Renewals.")
            )

    assert failed.status_code == 503 and unscreened.status_code == 201
    assert [r.outcome for r in _usage_records(caplog)] == ["unavailable"], (
        "a save no policy applied to made no guard call and logs nothing"
    )


@pytest.mark.asyncio
async def test_the_expects_hint_is_screened_on_create_and_update(db):
    """`expects` is read back into the model by the chat skill
    tools, so it is screened with the name and description."""
    w = await _world(db)
    guard = _Guard()
    before = await _skill_count(db)

    with guard.patched():
        async with AsyncClient(transport=ASGITransport(app=_app(w.user)), base_url="http://t") as c:
            body = {**_create_body(w, description="Plan it."), "expects": f"a {TERM} map"}
            resp = await c.post("/api/skills", json=body)
            ok = await c.post("/api/skills", json={**body, "expects": "a date range"})
            skill_id = ok.json()["id"]
            patched = await c.patch(f"/api/skills/{skill_id}", json={"expects": f"{TERM}"})

    assert resp.status_code == 422 and resp.json()["detail"] == REFUSAL
    assert ok.status_code == 201, ok.text
    assert patched.status_code == 422 and patched.json()["detail"] == REFUSAL
    assert guard.inputs[0] == (
        f"Skill name: Weekly recap\nWhat it should do: Plan it.\nWhat it expects: a {TERM} map"
    )
    assert guard.inputs[2] == f"What it expects: {TERM}"
    assert await _skill_count(db) == before + 1
