"""Integration tests for the service functions.

Direct-service coverage for the functions extracted from the independent
api-domain files — no HTTP layer involved (the routes themselves are
pinned by the pre-existing characterization suites: ``test_health.py``,
``test_mobile_oauth_return.py``, ``test_read_routes.py``,
``test_dev_auth_flag.py``, ``test_local_mcp_server_crud.py``, and the chat
turn suites):

- ``backend.services.chat_turn`` — the employee-chat turn loop's reads
- ``backend.services.oauth_consent`` — mobile-return registration/read +
  consent-declined audit
- ``backend.services.health`` — DB liveness probe
- ``backend.services.tenant_config.get_public_tenant_config``
- ``backend.services.local_mcp_servers`` — employee relay targets + report
- ``backend.services.rbac.list_accessible_skills``

Each test publishes its transactional session via ``_current_test_session``
so the services' seam sessions join the same rolled-back transaction
(established pattern).
"""

import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    DetailedViewMode,
    McpServerKind,
    OauthEventType,
)
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.governance import AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.db.models.tenant import TenantConfig
from backend.services.chat_turn import (
    get_answering_modalities,
    get_detailed_view_mode,
)
from backend.services.errors import NotFoundError
from backend.services.health import check_database
from backend.services.local_mcp_servers import list_relay_targets, report_discovered_tools
from backend.services.oauth_consent import (
    get_mobile_return_url,
    record_consent_declined,
    register_mobile_return_url,
)
from backend.services.rbac import list_accessible_skills
from backend.services.tenant_config import get_public_tenant_config
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    connect,
    conversation_selecting,
    grant_via_persona,
    make_persona,
    offer_skill,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session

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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_role_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _set_supervisor_model(db: AsyncSession, modalities: list[str] | None) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"model-{uuid.uuid4()}",
        display_name="Test Model",
        modalities=modalities,
    )
    db.add(model)
    await db.flush()
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", model.id)
    return model


async def _make_model_only(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"model-{uuid.uuid4()}",
        display_name="Group Model",
    )
    db.add(model)
    await db.flush()
    return model


async def _make_group(db: AsyncSession) -> Persona:
    """A persona (skill groups are gone)."""
    model = await _make_model_only(db)
    persona = Persona(name=f"persona-{uuid.uuid4()}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    return persona


async def _make_local_server(
    db: AsyncSession, *, enabled: bool = True, name: str | None = None
) -> tuple[McpServer, LocalMcpServer]:
    server = McpServer(
        display_name=f"Local Server {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.LOCAL,
        enabled=enabled,
    )
    db.add(server)
    await db.flush()
    local = LocalMcpServer(
        id=server.id,
        command="npx",
        args=["-y", "some-mcp"],
        env={"FOO": "bar"},
        declared_manifest={"tools": []},
    )
    db.add(local)
    await db.flush()
    return server, local


# ---------------------------------------------------------------------------
# chat_turn
# ---------------------------------------------------------------------------


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"modal-{uuid.uuid4().hex[:8]}@example.com",
        display_name="Modal",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


@pytest.mark.asyncio
async def test_get_answering_modalities_no_candidate_returns_none(db):
    # The gate reads the candidate personas' models — none
    # selected (or none usable) means the gate cannot apply.
    user = await _user(db)
    assert (
        await get_answering_modalities(
            user.id, conversation_id=None, persona_ids=[uuid.uuid4()], skill_id=None
        )
        is None
    )


@pytest.mark.asyncio
async def test_get_answering_modalities_unions_the_selected_personas_models(db):
    user = await _user(db)
    image_model = await _set_supervisor_model(db, ["image"])
    doc_model = await _set_supervisor_model(db, ["document"])
    p1 = await make_persona(db, model_id=image_model.id)
    p2 = await make_persona(db, model_id=doc_model.id)
    for p in (p1, p2):
        await connect(db, user.id, p.id)
    assert await get_answering_modalities(
        user.id, conversation_id=None, persona_ids=[p1.id, p2.id], skill_id=None
    ) == ["document", "image"]
    # An existing conversation's LIVE selection is what counts.
    conv = await conversation_selecting(db, user.id, p1.id)
    assert await get_answering_modalities(
        user.id, conversation_id=conv.id, persona_ids=[], skill_id=None
    ) == ["image"]


@pytest.mark.asyncio
async def test_get_answering_modalities_invoked_skill_reads_its_model_override(db):
    user = await _user(db)
    text_model = await _set_supervisor_model(db, None)
    image_model = await _set_supervisor_model(db, ["image"])
    persona = await make_persona(db, model_id=text_model.id)
    await connect(db, user.id, persona.id)
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, image_model.id)
    await offer_skill(db, persona.id, skill.id)
    assert (
        await get_answering_modalities(
            user.id, conversation_id=None, persona_ids=[persona.id], skill_id=None
        )
        == []
    )
    assert await get_answering_modalities(
        user.id, conversation_id=None, persona_ids=[persona.id], skill_id=skill.id
    ) == ["image"]


@pytest.mark.asyncio
async def test_get_answering_modalities_reads_the_first_usable_model_of_a_chain_first_list(db):
    """A candidate's model is the first ENABLED model
    of its expanded list — a chain as entry 1 stands for its members, a
    disabled first member is passed over, and later entries do not count."""
    from backend.db.models.providers import ModelChain, ModelChainMember

    user = await _user(db)
    disabled = await _set_supervisor_model(db, ["image", "document"])
    disabled.enabled = False
    first_usable = await _set_supervisor_model(db, ["image"])
    later = await _set_supervisor_model(db, ["document"])
    chain = ModelChain(name=f"Lead {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add_all(
        ModelChainMember(chain_id=chain.id, model_id=m.id, position=i)
        for i, m in enumerate([disabled, first_usable])
    )
    await db.flush()
    persona = await make_persona(db, model_id=later.id)
    await set_persona_models(db, persona.id, ("chain", chain.id), later.id)
    await connect(db, user.id, persona.id)

    assert await get_answering_modalities(
        user.id, conversation_id=None, persona_ids=[persona.id], skill_id=None
    ) == ["image"]

    # Nothing enabled in the list: the gate cannot apply.
    first_usable.enabled = False
    later.enabled = False
    await db.flush()
    assert (
        await get_answering_modalities(
            user.id, conversation_id=None, persona_ids=[persona.id], skill_id=None
        )
        is None
    )


@pytest.mark.asyncio
async def test_get_detailed_view_mode_no_tenant_row_defaults_off(db):
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()
    assert await get_detailed_view_mode() == DetailedViewMode.DEFAULT_OFF


@pytest.mark.asyncio
async def test_get_detailed_view_mode_reads_tenant_row(db):
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()
    db.add(
        TenantConfig(
            tenant_name="t",
            app_display_name="T",
            detailed_view_mode=DetailedViewMode.LOCKED_ON,
        )
    )
    await db.flush()
    assert await get_detailed_view_mode() == DetailedViewMode.LOCKED_ON


# ---------------------------------------------------------------------------
# oauth_consent
# ---------------------------------------------------------------------------


async def _make_pending(db: AsyncSession, user: User, server: McpServer) -> OauthConsentPending:
    pending = OauthConsentPending(
        state=uuid.uuid4(),
        user_id=user.id,
        mcp_server_id=server.id,
        original_request_context={"message_text": "hi"},
        expires_at=sa.func.now() + sa.text("interval '10 minutes'"),
    )
    db.add(pending)
    await db.flush()
    return pending


@pytest.mark.asyncio
async def test_register_and_read_mobile_return_url(db):
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    pending = await _make_pending(db, user, server)

    await register_mobile_return_url(pending.state, user.id, "collhive://signed-in")

    assert await get_mobile_return_url(str(pending.state)) == "collhive://signed-in"
    # Pre-existing context keys survive the merge.
    await db.refresh(pending)
    assert pending.original_request_context["message_text"] == "hi"


@pytest.mark.asyncio
async def test_register_mobile_return_url_wrong_owner_not_found(db):
    user = await _make_role_user(db)
    other = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    pending = await _make_pending(db, user, server)

    with pytest.raises(NotFoundError):
        await register_mobile_return_url(pending.state, other.id, "collhive://signed-in")


@pytest.mark.asyncio
async def test_register_mobile_return_url_missing_state_not_found(db):
    user = await _make_role_user(db)
    with pytest.raises(NotFoundError):
        await register_mobile_return_url(uuid.uuid4(), user.id, "collhive://signed-in")


@pytest.mark.asyncio
async def test_get_mobile_return_url_non_uuid_state_is_none(db):
    assert await get_mobile_return_url("not-a-uuid") is None


@pytest.mark.asyncio
async def test_get_mobile_return_url_unregistered_is_none(db):
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    pending = await _make_pending(db, user, server)
    assert await get_mobile_return_url(str(pending.state)) is None


@pytest.mark.asyncio
async def test_record_consent_declined_writes_audit_row(db):
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)

    await record_consent_declined(server.id, user.id)

    rows = (
        (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user.id,
                    AuditOauthEvent.mcp_server_id == server.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].event_type == OauthEventType.CONSENT_DECLINED
    assert rows[0].mcp_server_name == server.display_name


@pytest.mark.asyncio
async def test_record_consent_declined_missing_server_not_found(db):
    user = await _make_role_user(db)
    with pytest.raises(NotFoundError):
        await record_consent_declined(uuid.uuid4(), user.id)


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_database_true_against_live_db(db):
    assert await check_database() is True


@pytest.mark.asyncio
async def test_check_database_false_when_session_factory_broken():
    from backend.services._session import override_session_factory

    def _broken_factory():
        raise RuntimeError("no database")

    with override_session_factory(_broken_factory):
        assert await check_database() is False


# ---------------------------------------------------------------------------
# tenant_config.get_public_tenant_config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_public_tenant_config_not_found_when_no_row(db):
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()
    with pytest.raises(NotFoundError):
        await get_public_tenant_config()


@pytest.mark.asyncio
async def test_get_public_tenant_config_returns_row(db):
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()
    db.add(TenantConfig(tenant_name="acme", app_display_name="Acme Chat"))
    await db.flush()

    response = await get_public_tenant_config()
    assert response.tenant_name == "acme"
    assert response.app_display_name == "Acme Chat"


# ---------------------------------------------------------------------------
# local_mcp_servers — employee relay support
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_relay_targets_returns_enabled_local_only(db):
    server, local = await _make_local_server(db, enabled=True)
    disabled_server, _ = await _make_local_server(db, enabled=False)
    native = McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
    )
    db.add(native)
    await db.flush()

    targets = await list_relay_targets()
    ids = {t.id for t in targets}
    assert server.id in ids
    assert disabled_server.id not in ids
    assert native.id not in ids

    target = next(t for t in targets if t.id == server.id)
    assert target.display_name == server.display_name
    assert not hasattr(target, "name")
    assert target.command == local.command
    assert target.args == ["-y", "some-mcp"]
    assert target.env == {"FOO": "bar"}


@pytest.mark.asyncio
async def test_report_discovered_tools_stores_proposal(db):
    user = await _make_role_user(db)
    server, local = await _make_local_server(db)
    tools = [{"name": "t1", "inputSchema": {"type": "object"}}]

    result = await report_discovered_tools(server.id, tools, user.id)

    assert result.id == server.id
    assert result.discovered_manifest == {"tools": tools}
    assert result.discovered_by_user_id == user.id

    await db.refresh(local)
    assert local.discovered_manifest == {"tools": tools}
    # declared_manifest is NOT touched — discovery is a proposal only.
    assert local.declared_manifest == {"tools": []}


@pytest.mark.asyncio
async def test_report_discovered_tools_missing_server_not_found(db):
    user = await _make_role_user(db)
    with pytest.raises(NotFoundError):
        await report_discovered_tools(uuid.uuid4(), [], user.id)


# ---------------------------------------------------------------------------
# rbac — employee accessible reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_accessible_skills_returns_granted_skill(db):
    """A connected persona offering the skill → listed, with the persona in
    ``persona_ids``."""
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    group = await _make_group(db)
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t1"))
    await db.flush()
    persona = await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    skills = await list_accessible_skills(user.id)
    assert [s.id for s in skills] == [skill.id]
    assert skills[0].persona_ids == [persona.id]
    # Transfer shape, not an ORM row.
    from backend.schemas.employee import EmployeeSkill

    assert isinstance(skills[0], EmployeeSkill)


@pytest.mark.asyncio
async def test_list_accessible_skills_offered_but_not_connected_not_listed(db):
    """A skill offered by a persona the user
    is NOT connected to must not be listed — listing must match dispatch."""
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    group = await _make_group(db)
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t1"))
    await db.flush()
    await offer_skill(db, group.id, skill.id)
    # No connection.

    assert await list_accessible_skills(user.id) == []


@pytest.mark.asyncio
async def test_list_accessible_skills_disabled_skill_not_listed(db):
    """A disabled skill is never listed even when a connected
    persona offers it — dispatch can never reach it."""
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    group = await _make_group(db)
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Skill",
        enabled=False,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t1"))
    await db.flush()
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    assert await list_accessible_skills(user.id) == []


@pytest.mark.asyncio
async def test_list_accessible_skills_skill_in_disabled_group_not_listed(db):
    """A skill offered only by a disabled persona
    (``personas.enabled``) is never listed — routing never
    reaches a disabled persona."""
    user = await _make_role_user(db)
    server, _local = await _make_local_server(db)
    group = await _make_group(db)
    group.enabled = False
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t1"))
    await db.flush()
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    assert await list_accessible_skills(user.id) == []


@pytest.mark.asyncio
async def test_list_accessible_skills_empty_for_unknown_user(db):
    assert await list_accessible_skills(uuid.uuid4()) == []
