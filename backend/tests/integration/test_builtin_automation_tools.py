# ruff: noqa: F811 - the shared fixtures are imported by name
"""The chat automation tools (decisions 2026-11-23):
``list_my_automations``, ``read_my_automation``, ``create_my_automation``,
``update_my_automation``, ``delete_my_automation`` as built-in tools.

Covered: each tool through the real dispatch; the scope (only the caller's own
automations on the persona making the call; another user's, another persona's and an
admin-blueprint instance read as the same "not found"; a created automation lands on the
run's persona); the chat-only rule; the
approvals (validated by the approvals service, audited, on any AI step,
all-or-nothing on create); what the record streams hold; the classification; and the
forced ask rule in ``decide_ask``. The card itself (a grant and an admin ``dont_ask``
ignored, no "don't ask again") is in ``test_builtin_automation_forced_ask.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import func, select

from backend.agents.automation_ctx import ceiling_context
from backend.builtin_tools.registry import REGISTRY, builtin_manifest
from backend.db.constants import (
    AskBeforeTool,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    BuiltinTool,
    MaxAutonomy,
    ToolAskMode,
)
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationStepToolApproval,
)
from backend.db.models.configuration import ToolAskSetting
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.platform import SystemConfig
from backend.db.models.tenant import TenantConfig
from backend.mcp_client.mutating import infer_mutating
from backend.schemas.automations import AutomationCreate, AutomationSchedule
from backend.services import automations as automations_svc
from backend.services import tool_confirm
from backend.services.errors import NotFoundError
from backend.tests.fixtures.persona_access import make_personal_skill
from backend.tests.integration.test_builtin_skill_tools import (  # noqa: F401 - fixtures
    W,
    _retry_text,
    _run,
    _tool,
    _turn,
    _world,
    db,
)
from backend.tests.integration.test_environment_sessions_persona import _call, _script
from backend.tests.integration.test_own_automation_persona import _block

pytestmark = pytest.mark.asyncio

_NOT_FOUND = "No automation with that id among your own automations on this persona."
_MARKER = "SECRET-PROMPT-TEXT-91c2"
_CRON = {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}


async def _create(db, w: W, **extra) -> dict[str, Any]:
    args: dict[str, Any] = {
        "name": "Monday digest",
        "schedule": _CRON,
        "action_block_id": str(w.b0.id),
        "trigger_block_id": str(w.trigger.id),
        "delivery_block_id": str(w.delivery.id),
    }
    args.update(extra)
    return await _run(db, w, "create_my_automation", args)


async def _skill_automation(db, w: W, *, approve: bool = False, **kw) -> tuple[dict, str]:
    """A personal skill on P that may use w.srv's `do_thing` (a write: it asks under the
    shipped default), and an automation running it."""
    skill = await _run(
        db, w, "create_my_skill", {"name": "Doer", "tools": [_tool(w.srv, "do_thing")]}
    )
    skill_id = skill["skill"]["id"]
    args: dict[str, Any] = {
        "name": "Do it daily",
        "schedule": _CRON,
        "personal_skill_id": skill_id,
        "prompt": f"Do the thing. {_MARKER}",
        "trigger_block_id": str(w.trigger.id),
        "delivery_block_id": str(w.delivery.id),
    }
    if approve:
        args["approve_tools"] = [_tool(w.srv, "do_thing")]
    args.update(kw)
    return await _run(db, w, "create_my_automation", args), skill_id


def _needing(result: dict[str, Any]) -> list[str]:
    """The tools of ``tools_needing_approval`` on the test server (the persona also attaches the
    built-in tools, which write too)."""
    return sorted(t["tool"] for t in result["tools_needing_approval"] if t["tool"] == "do_thing")


async def _approved(db, automation_id: str) -> list[str]:
    rows = (
        await db.execute(
            select(AutomationStepToolApproval.mcp_tool).where(
                AutomationStepToolApproval.instance_step_id.in_(
                    automations_instance_step_ids(automation_id)
                )
            )
        )
    ).scalars()
    return sorted(rows)


def automations_step_ids(automation_id: str):
    from backend.db.models.automations import AutomationStep

    return select(AutomationStep.id).where(AutomationStep.automation_id == uuid.UUID(automation_id))


def automations_instance_step_ids(automation_id: str):
    from backend.db.models.automations import AutomationInstanceStep

    return select(AutomationInstanceStep.id).where(
        AutomationInstanceStep.step_id.in_(automations_step_ids(automation_id))
    )


# --- registry ----------


async def test_the_five_tools_are_registered_and_classified(db):
    reads = {"list_my_automations", "read_my_automation"}
    writes = {"create_my_automation", "update_my_automation", "delete_my_automation"}
    assert reads | writes <= {t.value for t in REGISTRY}
    manifest = {t["name"]: t for t in builtin_manifest()["tools"]}
    for name in reads:
        assert manifest[name]["annotations"]["readOnlyHint"] is True
    for name in writes:
        assert manifest[name]["annotations"]["readOnlyHint"] is False
    assert manifest["delete_my_automation"]["annotations"]["destructiveHint"] is True
    assert manifest["create_my_automation"]["annotations"]["destructiveHint"] is False
    w = await _world(db)
    for name in reads:
        assert await infer_mutating(db, w.builtin.id, name) is False
    for name in writes:
        assert await infer_mutating(db, w.builtin.id, name) is True
    # Only the two tools that take approve_tools can force the card, and only with it set.
    forcing = {t.value for t, s in REGISTRY.items() if s.forces_ask is not None}
    assert forcing == {"create_my_automation", "update_my_automation"}
    spec = REGISTRY[BuiltinTool.UPDATE_MY_AUTOMATION]
    assert spec.forces_ask({"approve_tools": [{"server_id": "x", "tool": "y"}]}) is True
    two = [{"server_id": "x", "tool": "y"}, {"server_id": "x", "tool": "z"}]
    assert spec.forces_ask({"approve_tools": two}) is True
    # Create forces the card too, for one tool and for two or more.
    create = REGISTRY[BuiltinTool.CREATE_MY_AUTOMATION]
    assert create.forces_ask({"approve_tools": two[:1]}) is True
    assert create.forces_ask({"approve_tools": two}) is True
    assert create.forces_ask({"approve_tools": []}) is False
    assert spec.forces_ask({"approve_tools": []}) is False
    assert spec.forces_ask({"enabled": True}) is False


# --- list / read ----------


async def test_list_returns_only_my_automations_on_this_persona_and_the_create_options(db):
    w = await _world(db)
    mine = await _create(db, w)
    on_q = await _run(
        db,
        w,
        "create_my_automation",
        {
            "name": "On Q",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        persona=w.q,
    )
    theirs = await _run(
        db,
        w,
        "create_my_automation",
        {
            "name": "Theirs",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        user=w.other,
    )
    skill = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Mine on P")
    await make_personal_skill(db, w.owner.id, w.q.id, display_name="Mine on Q")
    webhook_trigger = await _block(
        db, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.WEBHOOK, name="hook"
    )

    out = await _run(db, w, "list_my_automations")
    assert [a["id"] for a in out["automations"]] == [mine["automation"]["id"]]
    assert on_q["automation"]["id"] not in str(out) and theirs["automation"]["id"] not in str(out)
    [row] = out["automations"]
    assert row["name"] == "Monday digest" and row["enabled"] is True
    assert row["status"] == AutomationStatus.ACTIVE and row["trigger"] == "scheduled"
    assert row["schedule"]["cron"] == "0 9 * * 1" and row["schedule"]["timezone"] == "Europe/Berlin"
    assert row["schedule"]["summary"]
    assert row["last_run"] is None

    options = out["create_options"]
    assert str(w.trigger.id) in {b["id"] for b in options["trigger_blocks"]}
    assert str(w.b0.id) in {b["id"] for b in options["action_blocks"]}
    assert str(w.b2.id) not in {b["id"] for b in options["action_blocks"]}  # only Q's
    hook = next(b for b in options["trigger_blocks"] if b["id"] == str(webhook_trigger.id))
    assert hook["available_in_chat"] is True and "secret" in hook["note"]
    assert next(b for b in options["trigger_blocks"] if b["id"] == str(w.trigger.id))[
        "available_in_chat"
    ]
    assert [s["id"] for s in options["personal_skills"]] == [str(skill.id)]


async def test_read_returns_the_detail_and_recent_runs(db):
    w = await _world(db)
    created = await _create(db, w, prompt=f"say {_MARKER}")
    automation_id = created["automation"]["id"]
    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == uuid.UUID(automation_id)
            )
        )
    ).scalar_one()
    db.add(AutomationRun(instance_id=instance.id, trigger="manual", status="success"))
    await db.flush()
    out = await _run(db, w, "read_my_automation", {"automation_id": automation_id})
    detail = out["automation"]
    assert detail["id"] == automation_id and detail["schedule"]["cron"] == "0 9 * * 1"
    assert detail["action"]["kind"] == "block" and detail["action"]["block_id"] == str(w.b0.id)
    assert detail["action"]["params"] == {"prompt": f"say {_MARKER}"}
    assert [r["status"] for r in out["recent_runs"]] == ["success"]
    # A free-prompt step now lists every write of its persona, none approved.
    assert _needing(out) == ["do_thing"]


# --- scope ----------


async def test_scope_every_unreachable_automation_reads_as_the_same_not_found(db):
    w = await _world(db)
    on_q = await _run(
        db,
        w,
        "create_my_automation",
        {
            "name": "On Q",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        persona=w.q,
    )
    theirs = await _run(
        db,
        w,
        "create_my_automation",
        {
            "name": "Theirs",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        user=w.other,
    )
    mine = await _create(db, w)
    messages = set()
    for automation_id in (
        on_q["automation"]["id"],
        theirs["automation"]["id"],
        str(uuid.uuid4()),
        "not-a-uuid",
    ):
        for tool, extra in (
            ("read_my_automation", {}),
            ("update_my_automation", {"enabled": False}),
            ("delete_my_automation", {}),
        ):
            messages.add(await _retry_text(db, w, tool, {"automation_id": automation_id, **extra}))
    assert len(messages) == 1 and _NOT_FOUND in messages.pop()
    # Nothing moved: all three automations are still there and still enabled.
    for created in (on_q, theirs, mine):
        instance = (
            await db.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == uuid.UUID(created["automation"]["id"])
                )
            )
        ).scalar_one()
        assert instance.enabled is True


async def test_an_admin_blueprint_instance_is_not_found(db):
    w = await _world(db)
    blueprint = Automation(user_id=None, display_name="Shared", persona_id=None)
    db.add(blueprint)
    await db.flush()
    db.add(
        AutomationInstance(
            blueprint_id=blueprint.id,
            user_id=w.owner.id,
            enabled=True,
            status=AutomationStatus.ACTIVE,
        )
    )
    await db.flush()
    for tool in ("read_my_automation", "update_my_automation", "delete_my_automation"):
        args = {"automation_id": str(blueprint.id), "enabled": False}
        assert _NOT_FOUND in await _retry_text(db, w, tool, args)
    assert await db.get(Automation, blueprint.id) is not None


async def test_create_lands_on_the_run_persona_never_an_argument(db):
    w = await _world(db)
    out = await _create(db, w)
    row = await db.get(Automation, uuid.UUID(out["automation"]["id"]))
    assert (row.user_id, row.persona_id) == (w.owner.id, w.p.id)
    # No argument names a persona: an extra one is refused by the schema, never honoured.
    spec = REGISTRY[BuiltinTool.CREATE_MY_AUTOMATION]
    assert "persona_id" not in spec.input_schema["properties"]
    assert spec.input_schema["additionalProperties"] is False
    q = await _run(
        db,
        w,
        "create_my_automation",
        {
            "name": "Q's",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        persona=w.q,
    )
    assert (await db.get(Automation, uuid.UUID(q["automation"]["id"]))).persona_id == w.q.id
    # A persona the caller cannot use refuses the whole call.
    assert "not available" in await _retry_text(
        db,
        w,
        "create_my_automation",
        {
            "name": "Nope",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
        user=await _stranger(db),
    )


async def _stranger(db):
    from backend.tests.integration.test_automation_persona_runs import _user

    return await _user(db)


# --- CRUD ----------


async def test_create_update_delete_through_the_tools(db):
    w = await _world(db)
    created = await _create(db, w)
    view = created["automation"]
    assert created["status"] == "created" and view["enabled"] is True
    automation_id = view["id"]
    listed = await automations_svc.list_automations(w.owner.id)
    assert [a.id for a in listed] == [uuid.UUID(automation_id)]
    detail = await automations_svc.get_automation(w.owner.id, uuid.UUID(automation_id))
    assert [s.role for s in detail.steps] == ["trigger", "action", "delivery"]

    paused = await _run(
        db, w, "update_my_automation", {"automation_id": automation_id, "enabled": False}
    )
    assert paused["status"] == "updated" and paused["automation"]["enabled"] is False
    assert paused["automation"]["status"] == AutomationStatus.DISABLED

    moved = await _run(
        db,
        w,
        "update_my_automation",
        {
            "automation_id": automation_id,
            "enabled": True,
            "schedule": {"interval_seconds": 3600},
        },
    )
    assert moved["automation"]["enabled"] is True
    assert moved["automation"]["schedule"] == {
        "interval_seconds": 3600,
        "summary": "every 3600 seconds",
    }

    gone = await _run(db, w, "delete_my_automation", {"automation_id": automation_id})
    assert gone["status"] == "deleted" and gone["runs_deleted"] == 0
    assert "run history" in gone["note"] and "cannot be restored" in gone["note"]
    assert await automations_svc.list_automations(w.owner.id) == []
    assert _NOT_FOUND in await _retry_text(
        db, w, "read_my_automation", {"automation_id": automation_id}
    )


async def test_delete_reports_the_run_history_it_destroys(db):
    w = await _world(db)
    automation_id = (await _create(db, w))["automation"]["id"]
    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == uuid.UUID(automation_id)
            )
        )
    ).scalar_one()
    for _ in range(3):
        db.add(AutomationRun(instance_id=instance.id, trigger="manual", status="success"))
    await db.flush()
    out = await _run(db, w, "delete_my_automation", {"automation_id": automation_id})
    assert out["runs_deleted"] == 3 and "3 runs" in out["note"]
    count = (
        await db.execute(
            select(func.count())
            .select_from(AutomationRun)
            .where(AutomationRun.instance_id == instance.id)
        )
    ).scalar_one()
    assert count == 0


async def test_a_spread_is_set_and_refused_through_the_tools(db):
    """``schedule.jitter_seconds`` is in the tool's schema, validated by
    ``AutomationSchedule``, and the view carries it with the window summary."""
    from backend.builtin_tools.my_automations import CREATE_MY_AUTOMATION_SPEC

    schedule_schema = CREATE_MY_AUTOMATION_SPEC.input_schema["properties"]["schedule"]
    assert "jitter_seconds" in schedule_schema["properties"]
    assert "7200" in schedule_schema["properties"]["jitter_seconds"]["description"]

    w = await _world(db)
    created = await _create(
        db, w, schedule={"cron": "0 9 * * *", "timezone": "Europe/Berlin", "jitter_seconds": 7200}
    )
    view = created["automation"]
    assert view["schedule"]["jitter_seconds"] == 7200
    assert view["schedule"]["summary"] == "Every day between 09:00 and 11:00 (Europe/Berlin)"
    automation_id = view["id"]

    base = {"name": "x", "action_block_id": str(w.b0.id), "trigger_block_id": str(w.trigger.id)}
    base["delivery_block_id"] = str(w.delivery.id)
    over_gap = await _retry_text(
        db,
        w,
        "create_my_automation",
        {**base, "schedule": {"cron": "0 * * * *", "jitter_seconds": 3600}},
    )
    assert "3540" in over_gap
    with_interval = await _retry_text(
        db,
        w,
        "create_my_automation",
        {**base, "schedule": {"interval_seconds": 3600, "jitter_seconds": 600}},
    )
    assert "only valid together with cron" in with_interval

    moved = await _run(
        db,
        w,
        "update_my_automation",
        {"automation_id": automation_id, "schedule": {"cron": "0 8 * * 1", "jitter_seconds": 1800}},
    )
    assert moved["automation"]["schedule"]["summary"] == ("Mondays between 08:00 and 08:30 (UTC)")
    plain = await _run(
        db,
        w,
        "update_my_automation",
        {"automation_id": automation_id, "schedule": {"cron": "0 8 * * 1"}},
    )
    assert "jitter_seconds" not in plain["automation"]["schedule"]


async def test_create_validates_its_arguments_with_actionable_errors(db):
    w = await _world(db)
    base = {
        "name": "x",
        "schedule": _CRON,
        "action_block_id": str(w.b0.id),
        "trigger_block_id": str(w.trigger.id),
        "delivery_block_id": str(w.delivery.id),
    }

    async def bad(**over) -> str:
        args = {**base, **over}
        return await _retry_text(
            db, w, "create_my_automation", {k: v for k, v in args.items() if v is not None}
        )

    assert "name is required" in await bad(name=None)
    assert "schedule is required" in await bad(schedule=None)
    assert "cron" in await bad(schedule={"timezone": "UTC"})
    assert "not valid" in await bad(schedule={"cron": "not a cron"})
    assert "daily_at" in await bad(schedule={"daily_at": "09:00"})
    assert "exactly one" in await bad(personal_skill_id=str(uuid.uuid4()))
    assert "exactly one" in await bad(action_block_id=None)
    assert "not one of the available action blocks" in await bad(action_block_id=str(w.b2.id))
    assert "not one of the available trigger" in await bad(trigger_block_id=str(uuid.uuid4()))
    assert "is not a valid id" in await bad(delivery_block_id="nope")
    assert "prompt is required" in await bad(
        action_block_id=None, personal_skill_id=str(uuid.uuid4())
    )
    assert "not one of your skills" in await bad(
        action_block_id=None, personal_skill_id=str(uuid.uuid4()), prompt="p"
    )
    assert "approve_tools must be a list" in await bad(approve_tools="x")
    assert "nothing to change" in await _retry_text(
        db, w, "update_my_automation", {"automation_id": str(uuid.uuid4())}
    )
    assert await automations_svc.list_automations(w.owner.id) == []


async def test_a_personal_skill_of_another_user_or_persona_is_not_one_of_my_skills(db):
    w = await _world(db)
    theirs = await make_personal_skill(db, w.other.id, w.p.id)
    on_q = await make_personal_skill(db, w.owner.id, w.q.id)
    for skill in (theirs, on_q):
        text = await _retry_text(
            db,
            w,
            "create_my_automation",
            {
                "name": "x",
                "schedule": _CRON,
                "personal_skill_id": str(skill.id),
                "prompt": "do it",
                "trigger_block_id": str(w.trigger.id),
                "delivery_block_id": str(w.delivery.id),
            },
        )
        assert "not one of your skills" in text
    assert await automations_svc.list_automations(w.owner.id) == []


# --- webhooks (the secrets of a create are in test_message_secrets.py) ----------


async def test_a_schedule_cannot_be_set_on_a_webhook_automation(db):
    w = await _world(db)
    hook_trigger = await _block(
        db, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.WEBHOOK, name="hook"
    )
    # Built on the screen (the service), never through the tool. A webhook URL needs a
    # public URL (rolled back with the test).
    if (await db.execute(select(TenantConfig))).scalar_one_or_none() is None:
        db.add(
            TenantConfig(
                tenant_name="Test", app_display_name="Test", public_url="https://collhive.test"
            )
        )
        await db.flush()
    made = await automations_svc.create_automation(
        w.owner.id,
        AutomationCreate(
            display_name="Hooked",
            persona_id=w.p.id,
            trigger_block_id=hook_trigger.id,
            action_block_id=w.b0.id,
            delivery_block_id=w.delivery.id,
            schedule=AutomationSchedule(cron="0 9 * * 1"),
        ),
    )
    text = await _retry_text(
        db,
        w,
        "update_my_automation",
        {"automation_id": str(made.id), "schedule": {"cron": "0 8 * * *"}},
    )
    assert "webhook" in text and "Automations screen" in text
    read = await _run(db, w, "read_my_automation", {"automation_id": str(made.id)})
    assert read["automation"]["trigger"] == "webhook"
    assert "secret" not in str(read).lower()


# --- chat only ----------


async def test_the_write_tools_refuse_inside_an_automation_run_and_the_reads_work(db):
    w = await _world(db)
    automation_id = (await _create(db, w))["automation"]["id"]
    for ceiling in (MaxAutonomy.UNRESTRICTED, MaxAutonomy.READ_ONLY):
        async with ceiling_context(ceiling):
            for tool, args in (
                (
                    "create_my_automation",
                    {
                        "name": "n",
                        "schedule": _CRON,
                        "action_block_id": str(w.b0.id),
                    },
                ),
                ("update_my_automation", {"automation_id": automation_id, "enabled": False}),
                ("delete_my_automation", {"automation_id": automation_id}),
            ):
                text = await _retry_text(db, w, tool, args)
                assert "never from inside an automation run" in text
            assert (await _run(db, w, "list_my_automations"))["automations"]
            assert (await _run(db, w, "read_my_automation", {"automation_id": automation_id}))[
                "automation"
            ]
    # Nothing changed, and in chat the same calls work.
    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == uuid.UUID(automation_id)
            )
        )
    ).scalar_one()
    assert instance.enabled is True
    assert (await _run(db, w, "delete_my_automation", {"automation_id": automation_id}))[
        "status"
    ] == "deleted"


# --- approvals ----------


async def test_approve_tools_sets_the_step_approvals_through_the_automation_service_and_audits(
    db, monkeypatch
):
    audited: list[dict] = []
    monkeypatch.setattr(
        "backend.services.automation_tool_approvals.write_admin_action",
        lambda **kw: (
            audited.append(kw) if kw["action_type"] == "automation_step_tools_approved" else None
        ),
    )
    w = await _world(db)
    unapproved, _ = await _skill_automation(db, w)
    # The persona attaches the built-in server too, whose writes also ask: every tool the
    # step could call that asks is listed, `do_thing` among them.
    [needs] = [t for t in unapproved["tools_needing_approval"] if t["tool"] == "do_thing"]
    assert needs["server_id"] == str(w.srv.id)
    assert "asks before running" in unapproved["note"] or "ask before running" in unapproved["note"]
    assert unapproved["approved_tools"] == []
    assert await _approved(db, unapproved["automation"]["id"]) == []

    approved, _ = await _skill_automation(db, w, approve=True, name="Approved one")
    assert "do_thing" not in {t["tool"] for t in approved["tools_needing_approval"]}
    assert approved["approved_tools"] == [_tool(w.srv, "do_thing")]
    assert await _approved(db, approved["automation"]["id"]) == ["do_thing"]
    assert approved["automation"]["action"]["kind"] == "personal_skill"

    # Update: adds the approval to the first automation, then reads back clean.
    out = await _run(
        db,
        w,
        "update_my_automation",
        {
            "automation_id": unapproved["automation"]["id"],
            "approve_tools": [_tool(w.srv, "do_thing")],
        },
    )
    assert "do_thing" not in {t["tool"] for t in out["tools_needing_approval"]}
    assert await _approved(db, unapproved["automation"]["id"]) == ["do_thing"]
    read = await _run(
        db, w, "read_my_automation", {"automation_id": unapproved["automation"]["id"]}
    )
    assert "do_thing" not in {t["tool"] for t in read["tools_needing_approval"]}

    # One `automation_step_tools_approved` audit row per set that changed.
    assert len(audited) == 2
    assert {r["confirmed_payload"]["automation_id"] for r in audited} == {
        approved["automation"]["id"],
        unapproved["automation"]["id"],
    }
    assert all(r["admin_user_id"] == w.owner.id for r in audited)
    assert all(r["confirmed_payload"]["approved"][0]["tool"] == "do_thing" for r in audited)


async def test_approve_tools_is_validated_against_what_the_step_could_ask(db):
    w = await _world(db)
    # `peek` is read-only: it never asks, so there is nothing to approve. `other_srv` is
    # attached to Q only.
    for bogus in (_tool(w.srv, "peek"), _tool(w.other_srv, "do_thing"), _tool(w.srv, "nope")):
        text = await _retry_text(
            db,
            w,
            "create_my_automation",
            {
                "name": "x",
                "schedule": _CRON,
                "personal_skill_id": (
                    await _run(
                        db, w, "create_my_skill", {"name": "S", "tools": [_tool(w.srv, "do_thing")]}
                    )
                )["skill"]["id"],
                "prompt": "do it",
                "trigger_block_id": str(w.trigger.id),
                "delivery_block_id": str(w.delivery.id),
                "approve_tools": [bogus],
            },
        )
        assert text.startswith("Nothing was created") and "ask before" in text
        assert "nope" not in text  # a model-supplied tool name is never echoed
    # All or nothing: no automation was left behind.
    assert await automations_svc.list_automations(w.owner.id) == []
    # An update with a bogus tool changes nothing either.
    made, _ = await _skill_automation(db, w)
    text = await _retry_text(
        db,
        w,
        "update_my_automation",
        {
            "automation_id": made["automation"]["id"],
            "approve_tools": [_tool(w.srv, "peek")],
            "enabled": False,
        },
    )
    assert "ask before" in text
    assert await _approved(db, made["automation"]["id"]) == []
    assert (await _run(db, w, "read_my_automation", {"automation_id": made["automation"]["id"]}))[
        "automation"
    ]["enabled"] is True


async def test_approve_tools_works_on_a_free_prompt_or_shared_block_step(db):
    """Every AI step of an own automation can hold approvals, so the
    chat tool approves a write on a catalogue-block step too, validated against what the step
    could call, with the forced card unchanged."""
    w = await _world(db)
    made = await _create(db, w, approve_tools=[_tool(w.srv, "do_thing")])
    assert made["approved_tools"] == [{"server_id": str(w.srv.id), "tool": "do_thing"}]
    assert await _approved(db, made["automation"]["id"]) == ["do_thing"]
    assert _needing(made) == []
    # A tool the step cannot call is still refused, nothing created.
    text = await _retry_text(
        db,
        w,
        "create_my_automation",
        {
            "name": "y",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
            "approve_tools": [_tool(w.other_srv, "nope")],
        },
    )
    assert text.startswith("Nothing was created")
    # update adds approvals on a block step as well.
    other = await _create(db, w, name="Second")
    assert _needing(other) == ["do_thing"]
    assert all(
        t["makes_changes"] for t in other["tools_needing_approval"] if t["tool"] == "do_thing"
    )
    updated = await _run(
        db,
        w,
        "update_my_automation",
        {"automation_id": other["automation"]["id"], "approve_tools": [_tool(w.srv, "do_thing")]},
    )
    assert _needing(updated) == []
    assert await _approved(db, other["automation"]["id"]) == ["do_thing"]


async def test_create_without_approve_tools_lists_every_write_still_unapproved(db):
    w = await _world(db)
    made = await _create(db, w)
    assert _needing(made) == ["do_thing"]
    assert all(t["makes_changes"] for t in made["tools_needing_approval"])
    assert "make changes" in made["note"]
    read = await _run(db, w, "read_my_automation", {"automation_id": made["automation"]["id"]})
    assert _needing(read) == ["do_thing"]


# --- records ----------


async def test_no_record_stream_holds_a_prompt_but_the_ids_name_schedule_and_tools_are_there(db):
    w = await _world(db)
    skill = await _run(
        db, w, "create_my_skill", {"name": "Doer", "tools": [_tool(w.srv, "do_thing")]}
    )
    model, seen = _script(
        _call(
            "create_my_automation",
            name="Daily",
            schedule=_CRON,
            personal_skill_id=skill["skill"]["id"],
            prompt=f"Do it {_MARKER}",
            trigger_block_id=str(w.trigger.id),
            delivery_block_id=str(w.delivery.id),
        ),
        _call("list_my_automations"),
        ModelResponse(parts=[TextPart("Done.")]),
    )
    result, audit_id, _ = await _turn(db, w, model)
    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(steps) == 2
    records = [
        str([e.payload for e in events]),
        str([(s.arguments, s.response_summary) for s in steps]),
        str([c.arguments for c in result.calls]),
    ]
    for record in records:
        assert _MARKER not in record
    # The model itself saw the prompt back (the list result carries no params; the create
    # call's own argument did).
    create_step = steps[0]
    assert create_step.arguments["name"] == "Daily"
    assert create_step.arguments["schedule"] == _CRON
    assert create_step.arguments["personal_skill_id"] == skill["skill"]["id"]
    assert create_step.arguments["prompt_chars"] == len(f"Do it {_MARKER}")
    assert "prompt" not in create_step.arguments


async def test_the_audit_forms_keep_ids_names_schedules_and_approved_tools():
    spec = REGISTRY[BuiltinTool.CREATE_MY_AUTOMATION]
    recorded = spec.audit_arguments(
        {
            "name": "N",
            "schedule": _CRON,
            "action_block_id": "a",
            "prompt": _MARKER,
            "action_params": {"topic": _MARKER},
            "approve_tools": [{"server_id": "s", "tool": "t"}],
        }
    )
    assert recorded == {
        "name": "N",
        "schedule": _CRON,
        "action_block_id": "a",
        "prompt_chars": len(_MARKER),
        "action_param_keys": ["topic"],
        "approve_tools": [{"server_id": "s", "tool": "t"}],
    }
    result = spec.audit_result(
        {
            "status": "created",
            "automation": {
                "id": "i",
                "name": "N",
                "enabled": True,
                "status": "active",
                "trigger": "scheduled",
                "schedule": {"cron": "x"},
                "last_error": _MARKER,
                "action": {"block_id": "b", "params": {"prompt": _MARKER}},
            },
            "tools_needing_approval": [{"server_id": "s", "tool": "t", "label": "L"}],
        }
    )
    assert _MARKER not in str(result)
    assert result["automation"]["prompt_chars"] == len(_MARKER)
    assert result["tools_needing_approval"] == [{"server_id": "s", "tool": "t"}]


# --- the forced ask rule ----------


async def test_decide_ask_force_ask_beats_every_setting(db):
    w = await _world(db)
    tool = "create_my_automation"
    # An admin's dont_ask, a "never" default and a grant would all say "no card".
    db.add(
        ToolAskSetting(mcp_server_id=w.builtin.id, mcp_tool=tool, mode=ToolAskMode.DONT_ASK.value)
    )
    cfg = await db.get(SystemConfig, 1)
    if cfg is not None:
        cfg.ask_before_tool = AskBeforeTool.NEVER.value
    await db.flush()
    plain = await tool_confirm.decide_ask(db, w.builtin.id, tool, mutating=True, user_id=w.owner.id)
    assert plain.ask is False
    forced = await tool_confirm.decide_ask(
        db, w.builtin.id, tool, mutating=True, user_id=w.owner.id, force_ask=True
    )
    assert forced.ask is True and forced.source == "forced"


async def test_a_failed_cleanup_after_refused_approvals_says_the_automation_may_exist(
    db, monkeypatch, caplog
):
    w = await _world(db)
    skill = await _run(db, w, "create_my_skill", {"name": "S", "tools": [_tool(w.srv, "do_thing")]})

    async def boom(*_a, **_k):
        raise NotFoundError("gone")

    monkeypatch.setattr(automations_svc, "delete_automation", boom)
    with caplog.at_level("WARNING"):
        text = await _retry_text(
            db,
            w,
            "create_my_automation",
            {
                "name": "x",
                "schedule": _CRON,
                "personal_skill_id": skill["skill"]["id"],
                "prompt": "do it",
                "trigger_block_id": str(w.trigger.id),
                "delivery_block_id": str(w.delivery.id),
                "approve_tools": [_tool(w.srv, "peek")],
            },
        )
    assert "may have been created" in text and "Automations screen" in text
    assert "Nothing was created" not in text
    [made] = await automations_svc.list_automations(w.owner.id)
    assert any(str(made.id) in r.getMessage() for r in caplog.records)
