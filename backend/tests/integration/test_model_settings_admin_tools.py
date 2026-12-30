"""The Admin Assistant's tools for model chains and model settings.

- Chains: ``list_model_chains`` / ``get_model_chain`` (read) and
  ``create_model_chain`` / ``rename_model_chain`` / ``set_model_chain_members``
  / ``delete_model_chain`` (mutating) — thin adapters over
  ``backend.services.model_chains``.
- ``set_model_setting``: one tool for any model setting's ONE ordered model
  list (the four system settings, a persona, a skill override), through the
  owner's own update service and so ``model_settings.validate``.

Every mutating tool: confirm-gated (declined or unconfirmed runs nothing),
calls the shared service (no logic of its own), and a service refusal comes
back as the tool's error text. No LLM — ``run_admin_tool`` directly.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.actions import FocusElement, NavigateTo
from backend.admin_agent.tools import model_chains_write, model_settings_write
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    SystemModelSetting,
)
from backend.db.models.configuration import Skill
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.model_settings import SkillModelEntry, SystemModelEntry
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import ModelChain, ModelChainMember
from backend.services import model_settings
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import make_persona, set_persona_models
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_routing import _make_model, _make_provider

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

CHAIN_WRITE_TOOLS = (
    "create_model_chain",
    "rename_model_chain",
    "set_model_chain_members",
    "delete_model_chain",
)
MUTATING_TOOLS = (*CHAIN_WRITE_TOOLS, "set_model_setting")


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


async def _admin(db: AsyncSession) -> User:
    user = User(
        email=f"admin-{uuid.uuid4()}@test.local",
        display_name="Admin",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _chain(db: AsyncSession, name: str, model_ids: list[uuid.UUID]) -> ModelChain:
    chain = ModelChain(name=name)
    db.add(chain)
    await db.flush()
    for position, model_id in enumerate(model_ids):
        db.add(ModelChainMember(chain_id=chain.id, model_id=model_id, position=position))
    await db.flush()
    return chain


async def _config(db: AsyncSession) -> SystemConfig:
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
        await db.flush()
    return config


async def _run(tool_name: str, args: dict, actor, **kwargs):
    """``run_admin_tool`` plus a drain of the fire-and-forget audit writes."""
    tool = get_admin_tool(tool_name)
    assert tool is not None, tool_name
    ctx = kwargs.pop("audit_ctx", None) or AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    before = asyncio.all_tasks()
    result = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result, ctx


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_the_read_tools_are_read_only_and_never_navigate():
    for name in ("list_model_chains", "get_model_chain"):
        tool = get_admin_tool(name)
        assert tool is not None and tool.mutating is False and tool.on_success_ui is None


def test_every_write_tool_is_mutating():
    for name in MUTATING_TOOLS:
        tool = get_admin_tool(name)
        assert tool is not None, name
        assert tool.mutating is True, f"{name} must go through the confirm gate"


# ---------------------------------------------------------------------------
# The confirm gate — declined or unconfirmed runs nothing (every tool)
# ---------------------------------------------------------------------------

# Valid arguments per tool, and the service alias the tool calls.
_ID = str(uuid.uuid4())
_ARGS: dict[str, tuple[dict, str, object]] = {
    "create_model_chain": (
        {"name": "EU only", "model_ids": [_ID]},
        "_create_model_chain",
        model_chains_write,
    ),
    "rename_model_chain": (
        {"chain_id": _ID, "name": "X"},
        "_rename_model_chain",
        model_chains_write,
    ),
    "set_model_chain_members": (
        {"chain_id": _ID, "model_ids": [_ID]},
        "_set_model_chain_members",
        model_chains_write,
    ),
    "delete_model_chain": ({"chain_id": _ID}, "_delete_model_chain", model_chains_write),
    "set_model_setting": (
        {"setting": "guard", "models": [{"model_id": _ID}]},
        "_update_system_config",
        model_settings_write,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", MUTATING_TOOLS)
async def test_a_mutating_tool_without_a_confirmation_runs_nothing(db, tool_name):
    admin = await _admin(db)
    args, alias, module = _ARGS[tool_name]
    with patch.object(module, alias, AsyncMock()) as service:
        result, ctx = await _run(tool_name, args, admin)
    assert result.status == "confirm_required"
    service.assert_not_awaited()
    assert ctx.mutating_executed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", MUTATING_TOOLS)
async def test_a_declined_mutating_tool_runs_nothing(db, tool_name):
    admin = await _admin(db)
    args, alias, module = _ARGS[tool_name]
    asked: list[str] = []

    async def _decline(tool, _args):
        asked.append(tool.name)
        return False

    with patch.object(module, alias, AsyncMock()) as service:
        result, ctx = await _run(tool_name, args, admin, confirm_cb=_decline)
    assert asked == [tool_name]
    assert result.status == "declined"
    service.assert_not_awaited()
    assert ctx.mutating_executed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", CHAIN_WRITE_TOOLS)
async def test_an_approved_chain_tool_calls_the_chain_service(db, tool_name):
    """Thin: the tool is the service call — same function the REST adapter
    calls — and the run is marked as having written."""
    admin = await _admin(db)
    args, alias, module = _ARGS[tool_name]

    async def _approve(_tool, _args):
        return True

    with patch.object(module, alias, AsyncMock(return_value=None)) as service:
        result, ctx = await _run(tool_name, args, admin, confirm_cb=_approve)
    assert result.status == "success", result.error
    service.assert_awaited_once()
    assert service.await_args.args[0] is admin
    assert ctx.mutating_executed is True


# ---------------------------------------------------------------------------
# Chains, end to end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_and_get_read_the_chains(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    m1, m2 = [await _make_model(db, provider.id) for _ in range(2)]
    chain = await _chain(db, f"Chain {uuid.uuid4().hex[:6]}", [m2.id, m1.id])

    listed, _ = await _run("list_model_chains", {}, admin)
    assert listed.status == "success"
    mine = next(c for c in listed.payload if c.id == chain.id)
    assert [m.model_id for m in mine.members] == [m2.id, m1.id]

    got, _ = await _run("get_model_chain", {"chain_id": str(chain.id)}, admin)
    assert got.status == "success" and got.payload.name == chain.name


@pytest.mark.asyncio
async def test_create_rename_and_set_members_change_the_chain(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    m1, m2 = [await _make_model(db, provider.id) for _ in range(2)]
    name = f"EU {uuid.uuid4().hex[:6]}"

    created, ctx = await _run(
        "create_model_chain",
        {"name": name, "model_ids": [str(m1.id)]},
        admin,
        confirmed=True,
    )
    assert created.status == "success", created.error
    chain_id = created.payload.id
    # The panel lands on the Chains tab, on the new chain.
    assert ctx.actions == [
        NavigateTo(route="/admin/providers/chains"),
        FocusElement(selector=f'[data-agent-id="{chain_id}"]'),
    ]

    on_chain = [
        NavigateTo(route="/admin/providers/chains"),
        FocusElement(selector=f'[data-agent-id="{chain_id}"]'),
    ]
    renamed, ctx = await _run(
        "rename_model_chain", {"chain_id": str(chain_id), "name": f"{name}!"}, admin, confirmed=True
    )
    assert renamed.status == "success" and renamed.payload.name == f"{name}!"
    # An open Chains tab reloads.
    assert ctx.actions == on_chain

    members, ctx = await _run(
        "set_model_chain_members",
        {"chain_id": str(chain_id), "model_ids": [str(m2.id), str(m1.id)]},
        admin,
        confirmed=True,
    )
    assert members.status == "success"
    assert [m.model_id for m in members.payload.members] == [m2.id, m1.id]
    assert ctx.actions == on_chain


@pytest.mark.asyncio
async def test_a_chain_validation_refusal_comes_back_as_text(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    m1 = await _make_model(db, provider.id)
    result, _ = await _run(
        "create_model_chain",
        {"name": f"Dup {uuid.uuid4().hex[:6]}", "model_ids": [str(m1.id), str(m1.id)]},
        admin,
        confirmed=True,
    )
    assert result.status == "error"
    assert result.error == "A model may appear only once in a chain."


@pytest.mark.asyncio
async def test_deleting_a_chain_in_use_returns_its_usages_as_text(db):
    """The 409's usages — every setting whose model list names the chain —
    are the tool's refusal message, so the assistant can name them."""
    admin = await _admin(db)
    provider = await _make_provider(db)
    m1, m2 = [await _make_model(db, provider.id) for _ in range(2)]
    chain = await _chain(db, f"Busy {uuid.uuid4().hex[:6]}", [m2.id])
    persona = await make_persona(db, model_id=m1.id, name=f"Finance {uuid.uuid4().hex[:6]}")
    await set_persona_models(db, persona.id, m1.id, ("chain", chain.id))
    await set_system_models(db, "supervisor", m1.id, ("chain", chain.id))

    result, _ = await _run("delete_model_chain", {"chain_id": str(chain.id)}, admin, confirmed=True)

    assert result.status == "error"
    assert result.error == (
        f"Cannot delete the chain {chain.name!r}: it is still used. It is in the model "
        f"list of: the persona {persona.name!r}; the Supervisor setting. Remove it from "
        "those lists first, then delete it."
    )
    assert await db.get(ModelChain, chain.id) is not None


@pytest.mark.asyncio
async def test_deleting_an_unused_chain_deletes_it(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    m1 = await _make_model(db, provider.id)
    chain = await _chain(db, f"Idle {uuid.uuid4().hex[:6]}", [m1.id])
    result, ctx = await _run(
        "delete_model_chain", {"chain_id": str(chain.id)}, admin, confirmed=True
    )
    assert result.status == "success"
    assert result.payload == {"deleted": True, "chain_id": str(chain.id)}
    assert ctx.actions == [NavigateTo(route="/admin/providers/chains")]
    db.expunge_all()
    assert await db.get(ModelChain, chain.id) is None


@pytest.mark.asyncio
async def test_a_chain_write_is_audited_through_the_service(session_factory):
    """``audit_admin_actions`` comes from the chain service's own write —
    committed, so the fire-and-forget audit row can reference the admin."""
    async with session_factory() as s:
        admin = await _admin(s)
        provider = await _make_provider(s)
        m1 = await _make_model(s, provider.id)
        await s.commit()
    name = f"Audited {uuid.uuid4().hex[:6]}"
    result, _ = await _run(
        "create_model_chain", {"name": name, "model_ids": [str(m1.id)]}, admin, confirmed=True
    )
    assert result.status == "success", result.error
    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
    assert [r.action_type for r in rows] == [AdminActionType.MODEL_CHAIN_CREATED.value]


# ---------------------------------------------------------------------------
# set_model_setting — every owner, through the shared validation
# ---------------------------------------------------------------------------


def _spy_persist():
    """Wrap the one shared write step so a test can see the owner it ran for."""
    return patch.object(
        model_settings, "persist", side_effect=model_settings.persist, autospec=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [s.value for s in SystemModelSetting])
async def test_set_model_setting_sets_a_system_setting(db, setting):
    admin = await _admin(db)
    provider = await _make_provider(db)
    first, second, member = [await _make_model(db, provider.id) for _ in range(3)]
    chain = await _chain(db, f"C {uuid.uuid4().hex[:6]}", [member.id])
    await _config(db)
    # A chain as the FIRST entry is a valid list.
    models = [
        {"chain_id": str(chain.id)},
        {"model_id": str(first.id)},
        {"model_id": str(second.id)},
    ]

    with _spy_persist() as spy:
        result, ctx = await _run(
            "set_model_setting", {"setting": setting, "models": models}, admin, confirmed=True
        )
    assert result.status == "success", result.error
    assert result.payload["models"] == models
    assert "primary_model_id" not in result.payload and "backups" not in result.payload
    # The panel lands on Models, on THIS setting's tab.
    assert ctx.actions == [NavigateTo(route=f"/admin/models?tab={setting}")]
    owners = [c.args[1] for c in spy.call_args_list]
    assert model_settings.SettingOwner.system(SystemModelSetting(setting)) in owners

    stored = await model_settings.load_list(
        db, model_settings.SettingOwner.system(SystemModelSetting(setting))
    )
    assert [e.model_dump(mode="json") for e in stored] == models


@pytest.mark.asyncio
async def test_set_model_setting_sets_a_personas_list(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    first, other = [await _make_model(db, provider.id) for _ in range(2)]
    persona = await make_persona(db, model_id=first.id)

    with _spy_persist() as spy:
        result, ctx = await _run(
            "set_model_setting",
            {
                "setting": "persona",
                "owner_id": str(persona.id),
                "models": [{"model_id": str(other.id)}, {"model_id": str(first.id)}],
            },
            admin,
            confirmed=True,
        )
    assert result.status == "success", result.error
    assert result.payload["models"] == [{"model_id": str(other.id)}, {"model_id": str(first.id)}]
    assert ctx.actions == [NavigateTo(route="/admin/personas")]
    assert [c.args[1] for c in spy.call_args_list] == [
        model_settings.SettingOwner.persona(persona.id)
    ]


@pytest.mark.asyncio
async def test_set_model_setting_sets_a_skills_override(db):
    admin = await _admin(db)
    provider = await _make_provider(db)
    override, second = [await _make_model(db, provider.id) for _ in range(2)]
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()

    with _spy_persist() as spy:
        result, ctx = await _run(
            "set_model_setting",
            {
                "setting": "skill",
                "owner_id": str(skill.id),
                "models": [{"model_id": str(override.id)}, {"model_id": str(second.id)}],
            },
            admin,
            confirmed=True,
        )
    assert result.status == "success", result.error
    assert ctx.actions == [NavigateTo(route="/admin/automations/skills")]
    assert [c.args[1] for c in spy.call_args_list] == [model_settings.SettingOwner.skill(skill.id)]
    rows = (
        (
            await db.execute(
                select(SkillModelEntry)
                .where(SkillModelEntry.skill_id == skill.id)
                .order_by(SkillModelEntry.position)
            )
        )
        .scalars()
        .all()
    )
    assert [r.model_id for r in rows] == [override.id, second.id]
    # [] removes the override: the skill uses its persona's list.
    cleared, _ = await _run(
        "set_model_setting",
        {"setting": "skill", "owner_id": str(skill.id), "models": []},
        admin,
        confirmed=True,
    )
    assert cleared.status == "success" and cleared.payload["models"] == []


@pytest.mark.asyncio
async def test_a_setting_validation_refusal_comes_back_as_text(db):
    """The shared validator's message, unchanged: a persona always needs a
    model."""
    admin = await _admin(db)
    provider = await _make_provider(db)
    first = await _make_model(db, provider.id)
    persona = await make_persona(db, model_id=first.id)
    result, _ = await _run(
        "set_model_setting",
        {"setting": "persona", "owner_id": str(persona.id), "models": []},
        admin,
        confirmed=True,
    )
    assert result.status == "error"
    assert result.error == "This setting needs at least one model."


@pytest.mark.asyncio
async def test_an_unknown_chain_is_refused_as_text(db):
    admin = await _admin(db)
    await _config(db)
    missing = uuid.uuid4()
    result, _ = await _run(
        "set_model_setting",
        {"setting": "title_generator", "models": [{"chain_id": str(missing)}]},
        admin,
        confirmed=True,
    )
    assert result.status == "error"
    assert result.error == f"Unknown model chain id(s): ['{missing}']"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"setting": "persona", "models": []}, "owner_id is required for a persona setting."),
        (
            {"setting": "guard", "owner_id": _ID, "models": []},
            "owner_id is only for a persona, persona_check or skill setting, not 'guard'.",
        ),
    ],
)
async def test_a_malformed_call_is_refused_as_text_and_changes_nothing(db, args, message):
    admin = await _admin(db)
    with (
        patch.object(model_settings_write, "_update_system_config", AsyncMock()) as system,
        patch.object(model_settings_write, "_update_persona", AsyncMock()) as persona,
    ):
        result, _ = await _run("set_model_setting", args, admin, confirmed=True)
    assert (result.status, result.error) == ("error", message)
    system.assert_not_awaited()
    persona.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_call_without_models_is_refused_by_the_input_schema(db):
    admin = await _admin(db)
    result, _ = await _run("set_model_setting", {"setting": "guard"}, admin, confirmed=True)
    assert result.status == "error" and "models" in (result.error or "")


@pytest.mark.asyncio
async def test_a_setting_write_is_audited_through_the_owners_service(session_factory):
    async with session_factory() as s:
        admin = await _admin(s)
        provider = await _make_provider(s)
        first, second = [await _make_model(s, provider.id) for _ in range(2)]
        await _config(s)
        await s.commit()
    result, _ = await _run(
        "set_model_setting",
        {
            "setting": "guard",
            "models": [{"model_id": str(first.id)}, {"model_id": str(second.id)}],
        },
        admin,
        confirmed=True,
    )
    assert result.status == "success", result.error
    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
        await s.execute(delete(SystemModelEntry))
        await s.commit()
    assert [r.action_type for r in rows] == [AdminActionType.CONFIG_FIX_APPLIED.value]
    assert rows[0].confirmed_payload["guard_models"] == [
        {"model_id": str(first.id)},
        {"model_id": str(second.id)},
    ]


@pytest.mark.asyncio
async def test_update_system_config_touching_a_model_setting_lands_on_that_models_tab(db):
    """The system model settings live on
    Admin → Models, one tab each, so a patch touching one navigates to ITS
    tab (the first, in Supervisor / Admin Assistant / title / guard order,
    when it touches several; System otherwise — ``test_system_config_admin_tools``)."""
    admin = await _admin(db)
    provider = await _make_provider(db)
    guard = await _make_model(db, provider.id)
    await _config(db)
    result, ctx = await _run(
        "update_system_config",
        {"guard_models": [{"model_id": str(guard.id)}]},
        admin,
        confirmed=True,
    )
    assert result.status == "success", result.error
    assert [e.model_id for e in result.payload.guard_models] == [guard.id]
    assert ctx.actions == [NavigateTo(route="/admin/models?tab=guard")]

    result, ctx = await _run(
        "update_system_config",
        {
            "title_generator_models": [{"model_id": str(guard.id)}],
            "admin_agent_models": [{"model_id": str(guard.id)}],
        },
        admin,
        confirmed=True,
    )
    assert result.status == "success", result.error
    assert ctx.actions == [NavigateTo(route="/admin/models?tab=admin_agent")]
