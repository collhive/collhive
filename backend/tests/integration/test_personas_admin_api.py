"""Integration tests for the admin Personas REST API.

HTTP-level: proves the thin REST adapter in ``backend/api/admin/personas.py``
translates ``ServiceError``s to the right status codes and returns the right
response shapes. Business-logic edge cases (validation details, the
also_in/classification derivations, idempotency) are covered exhaustively in
``test_personas_service.py`` — this file does not re-derive them, only
confirms the transport wiring. Mirrors
``test_admin_automation_blocks.py``'s ``_make_app``/``db``/``session_factory``
pattern.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.automations import Automation
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_provider_and_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    return model


async def _make_persona(
    db: AsyncSession, *, model: LlmModel, name: str = "Test Persona"
) -> Persona:
    persona = Persona(name=name)
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    return persona


async def _make_skill(db: AsyncSession, *, model: LlmModel) -> Skill:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="A Skill")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t", mutating=False))
    await db.flush()
    return skill


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


# ---------------------------------------------------------------------------
# Auth required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_personas_requires_auth():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/personas")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# List / Get
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_personas_returns_200_with_rows(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Sales Ops")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/personas")

    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()}
    assert str(persona.id) in ids


@pytest.mark.asyncio
async def test_get_persona_returns_200_with_detail(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Finance")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/personas/{persona.id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "Finance"
    assert body["skills"] == []
    assert body["automations"] == []
    assert "access" not in body  # persona grants went


@pytest.mark.asyncio
async def test_get_persona_unknown_id_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/personas/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_persona_returns_201(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/personas",
            json={
                "name": "Marketing",
                "description": "Drafts campaigns",
                "models": [{"model_id": str(model.id)}],
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "Marketing"
    assert body["enabled"] is True
    assert "owner_user_id" not in body
    assert "skill_group_id" not in body


@pytest.mark.asyncio
async def test_create_persona_bad_model_returns_422(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/personas", json={"name": "Bad", "models": [{"model_id": str(uuid.uuid4())}]}
        )

    # The shared model-settings validation, with its code.
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "unknown_model"
    assert resp.json()["detail"]["setting"] == "models"


@pytest.mark.asyncio
async def test_create_persona_missing_fields_returns_422(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/personas", json={"name": "No Model"})

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_persona_duplicate_name_case_insensitive_returns_409(db):
    """`personas.name` is case-insensitively unique — creating
    a second persona named a case-variant of an existing one is a 409, not
    a raw IntegrityError-turned-500, and the message names the collision."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/personas",
            json={"name": "finance", "models": [{"model_id": str(model.id)}]},
        )

    assert resp.status_code == 409
    assert "Finance" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Patch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_persona_returns_200_with_updated_fields(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Original")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{persona.id}", json={"name": "Renamed"})

    assert resp.status_code == 200
    assert resp.json()["name"] == "Renamed"


@pytest.mark.asyncio
async def test_patch_persona_unknown_id_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{uuid.uuid4()}", json={"name": "Nope"})

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_patch_persona_rename_to_existing_name_case_insensitive_returns_409(db):
    """Renaming a persona to a case-variant of ANOTHER
    persona's name is a 409; excludes the persona's OWN row (see the
    sibling test right below) so a same-persona case-only rename is not
    mistaken for a collision."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")
    other = await _make_persona(db, model=model, name="Support")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{other.id}", json={"name": "FINANCE"})

    assert resp.status_code == 409
    assert "Finance" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_patch_persona_rename_to_own_current_name_different_case_returns_200(db):
    """Renaming a persona to a case-variant of its OWN current
    name is not a conflict against itself."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Finance")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{persona.id}", json={"name": "FINANCE"})

    assert resp.status_code == 200
    assert resp.json()["name"] == "FINANCE"


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_persona_returns_204(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/personas/{persona.id}")

    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_delete_persona_offering_skills_succeeds_and_keeps_the_skills(db):
    """A persona delete is never refused — its attachments
    cascade, the shared skills themselves stay in the library."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, model=model)
    db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
    await db.flush()
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/personas/{persona.id}")

    assert resp.status_code == 204
    assert await db.get(Skill, skill.id) is not None


@pytest.mark.asyncio
async def test_list_personas_rows_carry_no_owner(db):
    """Private personas are retired: no listed row carries an owner
    field, and an unknown ``?include_private`` query param is just ignored."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    shared = await _make_persona(db, model=model, name=f"Shared {uuid.uuid4().hex[:6]}")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        plain = await client.get("/api/admin/personas")
        shown = await client.get("/api/admin/personas", params={"include_private": "true"})

    assert plain.status_code == shown.status_code == 200
    assert [p["id"] for p in plain.json()] == [p["id"] for p in shown.json()]
    assert str(shared.id) in {p["id"] for p in plain.json()}
    assert all("owner_user_id" not in p and "owner_email" not in p for p in shown.json())


@pytest.mark.asyncio
async def test_delete_persona_unknown_id_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/personas/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Attach / detach skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_skill_returns_200_with_summary(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/personas/{persona.id}/skills", json={"skill_id": str(skill.id)}
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == str(skill.id)
    assert body["tool_count"] == 1


@pytest.mark.asyncio
async def test_attach_skill_unknown_skill_returns_400(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/personas/{persona.id}/skills", json={"skill_id": str(uuid.uuid4())}
        )

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_attach_skill_unknown_persona_returns_404(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    skill = await _make_skill(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/personas/{uuid.uuid4()}/skills", json={"skill_id": str(skill.id)}
        )

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_detach_skill_returns_204(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        attach_resp = await client.post(
            f"/api/admin/personas/{persona.id}/skills", json={"skill_id": str(skill.id)}
        )
        assert attach_resp.status_code == 200
        resp = await client.delete(f"/api/admin/personas/{persona.id}/skills/{skill.id}")

    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_detach_skill_not_attached_returns_404(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/personas/{persona.id}/skills/{skill.id}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Automation attach/detach
# ---------------------------------------------------------------------------


async def _make_blueprint(db: AsyncSession, *, display_name: str = "Test Blueprint") -> Automation:
    blueprint = Automation(user_id=None, display_name=display_name)
    db.add(blueprint)
    await db.flush()
    return blueprint


@pytest.mark.asyncio
async def test_attach_automation_returns_200_and_summary(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/personas/{persona.id}/automations/{blueprint.id}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == str(blueprint.id)
    assert body["display_name"] == "Test Blueprint"


@pytest.mark.asyncio
async def test_attach_automation_unknown_persona_returns_404(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/personas/{uuid.uuid4()}/automations/{blueprint.id}")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_attach_automation_unknown_blueprint_returns_400(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/personas/{persona.id}/automations/{uuid.uuid4()}")

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_attach_automation_private_blueprint_returns_400_and_never_surfaces(db):
    """An employee's PRIVATE automation cannot be attached to a persona: 400, and it
    never surfaces on the persona."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    employee = await _make_admin_user(db)
    private_automation = Automation(user_id=employee.id, display_name="My private automation")
    db.add(private_automation)
    await db.flush()
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        attach_resp = await client.post(
            f"/api/admin/personas/{persona.id}/automations/{private_automation.id}"
        )
        assert attach_resp.status_code == 400, attach_resp.text

        detail_resp = await client.get(f"/api/admin/personas/{persona.id}")
    assert detail_resp.json()["automations"] == []


@pytest.mark.asyncio
async def test_detach_automation_returns_204(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        attach_resp = await client.post(
            f"/api/admin/personas/{persona.id}/automations/{blueprint.id}"
        )
        assert attach_resp.status_code == 200
        resp = await client.delete(f"/api/admin/personas/{persona.id}/automations/{blueprint.id}")

    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_detach_automation_not_attached_returns_404(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/personas/{persona.id}/automations/{blueprint.id}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Tool calls per answer (hard / soft limit) and per
# automation step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_persona_reads_the_default_limits_and_patches_them(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Limits")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/api/admin/personas")
        [row] = [p for p in listed.json() if p["id"] == str(persona.id)]
        # Off, never ask, and 50 per automation step.
        assert (
            row["tool_call_hard_limit"],
            row["tool_call_soft_limit"],
            row["automation_tool_call_hard_limit"],
        ) == (None, None, 50)

        resp = await client.patch(
            f"/api/admin/personas/{persona.id}",
            json={
                "tool_call_hard_limit": 20,
                "tool_call_soft_limit": 6,
                "automation_tool_call_hard_limit": 100,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert (
            body["tool_call_hard_limit"],
            body["tool_call_soft_limit"],
            body["automation_tool_call_hard_limit"],
        ) == (20, 6, 100)

        # A patch of one is checked against the stored other; null clears soft.
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}", json={"tool_call_soft_limit": None}
        )
        assert resp.status_code == 200
        assert resp.json()["tool_call_soft_limit"] is None
        detail = await client.get(f"/api/admin/personas/{persona.id}")
        assert detail.json()["tool_call_hard_limit"] == 20

        # An explicit null turns a hard limit OFF; an omitted key leaves it.
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}",
            json={"tool_call_hard_limit": None, "automation_tool_call_hard_limit": None},
        )
        assert resp.status_code == 200
        assert resp.json()["tool_call_hard_limit"] is None
        assert resp.json()["automation_tool_call_hard_limit"] is None
        resp = await client.patch(f"/api/admin/personas/{persona.id}", json={"name": "Renamed"})
        assert resp.json()["tool_call_hard_limit"] is None
        assert resp.json()["automation_tool_call_hard_limit"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "code", "field"),
    [
        ({"tool_call_hard_limit": 0}, "hard_limit_out_of_range", "tool_call_hard_limit"),
        ({"tool_call_hard_limit": 101}, "hard_limit_out_of_range", "tool_call_hard_limit"),
        (
            {"automation_tool_call_hard_limit": 0},
            "automation_limit_out_of_range",
            "automation_tool_call_hard_limit",
        ),
        (
            {"automation_tool_call_hard_limit": 101},
            "automation_limit_out_of_range",
            "automation_tool_call_hard_limit",
        ),
        ({"tool_call_soft_limit": 0}, "soft_limit_out_of_range", "tool_call_soft_limit"),
        ({"tool_call_soft_limit": 101}, "soft_limit_out_of_range", "tool_call_soft_limit"),
        (
            {"tool_call_hard_limit": 5, "tool_call_soft_limit": 5},
            "soft_limit_not_below_hard",
            "tool_call_soft_limit",
        ),
        (
            {"tool_call_hard_limit": 5, "tool_call_soft_limit": 8},
            "soft_limit_not_below_hard",
            "tool_call_soft_limit",
        ),
    ],
)
async def test_patch_refuses_limits_out_of_bounds_with_a_structured_422(db, body, code, field):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name=f"Bounds-{uuid.uuid4().hex[:6]}")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{persona.id}", json=body)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert (detail["code"], detail["field"]) == (code, field)
    assert detail["message"]
    await db.refresh(persona)
    assert (
        persona.tool_call_hard_limit,
        persona.tool_call_soft_limit,
        persona.automation_tool_call_hard_limit,
    ) == (None, None, 50)


@pytest.mark.asyncio
async def test_a_soft_limit_up_to_the_max_is_allowed_while_the_hard_limit_is_off(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="SoftOnly")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}", json={"tool_call_soft_limit": 100}
        )
        assert resp.status_code == 200
        assert resp.json()["tool_call_hard_limit"] is None
        assert resp.json()["tool_call_soft_limit"] == 100
        # Setting a hard limit at/below the stored soft one is refused.
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}", json={"tool_call_hard_limit": 100}
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "soft_limit_not_below_hard"


@pytest.mark.asyncio
async def test_lowering_the_hard_limit_below_a_stored_soft_one_is_refused(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Lowering")
    persona.tool_call_hard_limit = 10
    persona.tool_call_soft_limit = 8
    await db.flush()
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}", json={"tool_call_hard_limit": 6}
        )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "soft_limit_not_below_hard"


@pytest.mark.asyncio
async def test_create_defaults_to_no_hard_limit_and_takes_the_limits(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        plain = await client.post(
            "/api/admin/personas",
            json={"name": f"Plain-{uuid.uuid4().hex[:6]}", "models": [{"model_id": str(model.id)}]},
        )
        ok = await client.post(
            "/api/admin/personas",
            json={
                "name": f"Created-{uuid.uuid4().hex[:6]}",
                "models": [{"model_id": str(model.id)}],
                "tool_call_hard_limit": 7,
                "tool_call_soft_limit": 3,
                "automation_tool_call_hard_limit": None,
            },
        )
        bad = await client.post(
            "/api/admin/personas",
            json={
                "name": f"Bad-{uuid.uuid4().hex[:6]}",
                "models": [{"model_id": str(model.id)}],
                "tool_call_hard_limit": 10,
                "tool_call_soft_limit": 12,
            },
        )
        bad_hard = await client.post(
            "/api/admin/personas",
            json={
                "name": f"BadHard-{uuid.uuid4().hex[:6]}",
                "models": [{"model_id": str(model.id)}],
                "tool_call_hard_limit": 101,
            },
        )
        bad_auto = await client.post(
            "/api/admin/personas",
            json={
                "name": f"BadAuto-{uuid.uuid4().hex[:6]}",
                "models": [{"model_id": str(model.id)}],
                "automation_tool_call_hard_limit": 0,
            },
        )

    assert plain.status_code == 201, plain.text
    assert (
        plain.json()["tool_call_hard_limit"],
        plain.json()["tool_call_soft_limit"],
        plain.json()["automation_tool_call_hard_limit"],
    ) == (None, None, 50)
    assert ok.status_code == 201, ok.text
    assert (
        ok.json()["tool_call_hard_limit"],
        ok.json()["tool_call_soft_limit"],
        ok.json()["automation_tool_call_hard_limit"],
    ) == (7, 3, None)
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "soft_limit_not_below_hard"
    assert bad_hard.status_code == 422
    assert bad_hard.json()["detail"]["code"] == "hard_limit_out_of_range"
    assert bad_auto.status_code == 422
    assert bad_auto.json()["detail"]["code"] == "automation_limit_out_of_range"


@pytest.mark.asyncio
async def test_the_failure_limit_defaults_to_ten_patches_and_is_refused_out_of_range(db):
    """`tool_failure_retry_limit` — default 10 on create, list and
    detail carry it, a PATCH sets it, out of 1..100 is a structured 422, and an
    explicit null is a 400 (it is never off)."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/admin/personas",
            json={"name": f"Fail-{uuid.uuid4().hex[:6]}", "models": [{"model_id": str(model.id)}]},
        )
        assert created.status_code == 201, created.text
        assert created.json()["tool_failure_retry_limit"] == 10
        pid = created.json()["id"]

        listed = await client.get("/api/admin/personas")
        [row] = [p for p in listed.json() if p["id"] == pid]
        assert row["tool_failure_retry_limit"] == 10

        resp = await client.patch(
            f"/api/admin/personas/{pid}", json={"tool_failure_retry_limit": 3}
        )
        assert resp.status_code == 200
        assert resp.json()["tool_failure_retry_limit"] == 3
        detail = await client.get(f"/api/admin/personas/{pid}")
        assert detail.json()["tool_failure_retry_limit"] == 3

        for bad in (0, 101):
            resp = await client.patch(
                f"/api/admin/personas/{pid}", json={"tool_failure_retry_limit": bad}
            )
            assert resp.status_code == 422
            assert resp.json()["detail"]["code"] == "failure_limit_out_of_range"
            assert resp.json()["detail"]["field"] == "tool_failure_retry_limit"
        resp = await client.patch(
            f"/api/admin/personas/{pid}", json={"tool_failure_retry_limit": None}
        )
        assert resp.status_code == 400
        assert (await client.get(f"/api/admin/personas/{pid}")).json()[
            "tool_failure_retry_limit"
        ] == 3

        bad_create = await client.post(
            "/api/admin/personas",
            json={
                "name": f"FailBad-{uuid.uuid4().hex[:6]}",
                "models": [{"model_id": str(model.id)}],
                "tool_failure_retry_limit": 101,
            },
        )
        assert bad_create.status_code == 422
        assert bad_create.json()["detail"]["code"] == "failure_limit_out_of_range"
