# ruff: noqa: F811 - the shared fixtures are imported by name
"""Renaming an automation (decisions 2026-11-24).

* An enabled blueprint's INSTANCE gets a name of its own (``automation_instances.display_name``,
  migration 0197); it never changes the shared blueprint; ``null`` / blank clears it.
* The effective name (instance's own, else the blueprint's) is what every read site shows.
* Names are unique per employee (case and surrounding whitespace ignored) on every create
  and rename path: REST create / PATCH, the instance PATCH, the starter flow's numbering and
  the chat tools. An admin's blueprint rename is never refused.
* The conversations the automation made follow a rename, unless the employee named them.
* An employee's rename writes an ``automation_renamed`` trace row.
"""

from __future__ import annotations

import uuid
from uuid import UUID

import pytest
from sqlalchemy import select

from backend.automations.runner import _get_or_create_conversation
from backend.db.constants import (
    AutomationRunStatus,
    AutomationTrigger,
    StepRole,
    TraceEventType,
)
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AgentTraceEvent
from backend.schemas.automation_blueprints_admin import BlueprintAdminPatch
from backend.services import automation_blueprints_admin as admin_svc
from backend.services import automations as automations_svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import create_conversation
from backend.services.automation_names import follow_rename
from backend.services.employee_personas import list_accessible_personas
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import offer_blueprint
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_automation_blueprints_api import (
    _make_published_blueprint,
)
from backend.tests.integration.test_automation_persona_runs import _user
from backend.tests.integration.test_builtin_automation_tools import (  # noqa: F401 - fixtures
    _create,
    _run,
    _world,
    db,
)
from backend.tests.integration.test_own_automation_persona import _client

pytestmark = pytest.mark.asyncio


def _body(w, name: str, **extra) -> dict:
    return {
        "display_name": name,
        "persona_id": str(w.p.id),
        "trigger_block_id": str(w.trigger.id),
        "action_block_id": str(w.b0.id),
        "action_params": {},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(w.delivery.id),
        **extra,
    }


async def _own(client, w, name: str) -> dict:
    resp = await client.post("/api/automations", json=_body(w, name))
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _shared(db, w, *, name: str = "Weekly digest", users=()) -> Automation:
    blueprint, *_ = await _make_published_blueprint(
        db,
        display_name=name,
        trigger_block=w.trigger,
        action_block=w.b0,
        delivery_block=w.delivery,
        trigger_params={"interval_seconds": 3600},
    )
    await offer_blueprint(db, blueprint.id, *(u.id for u in users), persona_id=w.p.id)
    return blueprint


async def _enable(client, blueprint_id) -> dict:
    resp = await client.post(f"/api/automations/blueprints/{blueprint_id}/enable", json={})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _rename_instance(client, blueprint_id, name):
    return await client.patch(
        f"/api/automations/blueprints/{blueprint_id}/instance", json={"display_name": name}
    )


async def _title(db, conversation_id, user_id) -> str | None:
    conv = await db.get(Conversation, conversation_id)
    await db.refresh(conv)
    if conv.title is None:
        return None
    return await decrypt_message_content(db, conv.title, user_id)


# --- the instance's own name -----------------------------------------------------------


async def test_an_instance_rename_never_changes_the_shared_blueprint(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner, w.other])
    async with _client(w.owner) as mine, _client(w.other) as theirs:
        await _enable(mine, blueprint.id)
        await _enable(theirs, blueprint.id)
        resp = await _rename_instance(mine, blueprint.id, "  My Monday digest  ")
        assert resp.status_code == 200, resp.text
        assert resp.json()["display_name"] == "My Monday digest"
        other_view = (
            await theirs.get(f"/api/automations/blueprints/{blueprint.id}/instance")
        ).json()

    await db.refresh(blueprint)
    assert blueprint.display_name == "Weekly digest"
    assert other_view["display_name"] == "Weekly digest"
    rows = {
        i.user_id: i.display_name
        for i in (
            await db.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
            )
        )
        .scalars()
        .all()
    }
    assert rows == {w.owner.id: "My Monday digest", w.other.id: None}


async def test_null_or_blank_clears_the_instance_name_and_the_blueprints_returns(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        await _enable(client, blueprint.id)
        assert (await _rename_instance(client, blueprint.id, "Mine")).json()[
            "display_name"
        ] == "Mine"
        cleared = await _rename_instance(client, blueprint.id, None)
        assert cleared.json()["display_name"] == "Weekly digest"
        await _rename_instance(client, blueprint.id, "Mine again")
        blank = await _rename_instance(client, blueprint.id, "   ")
        assert blank.json()["display_name"] == "Weekly digest"
        assert (
            await client.patch(
                f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
            )
        ).json()["display_name"] == "Weekly digest", "an omitted display_name leaves it alone"
    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
        )
    ).scalar_one()
    assert instance.display_name is None


async def test_the_blueprint_listing_and_the_workforce_rows_show_the_effective_name(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        await _enable(client, blueprint.id)
        await _rename_instance(client, blueprint.id, "Mine")
        listing = (await client.get("/api/automations/blueprints")).json()
    assert [b["display_name"] for b in listing if b["id"] == str(blueprint.id)] == ["Mine"]
    personas = await list_accessible_personas(w.owner.id)
    names = [a.display_name for p in personas for a in p.automations]
    assert names == ["Mine"]


async def test_a_conversation_made_by_the_runner_is_titled_with_the_effective_name(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        await _enable(client, blueprint.id)
        await _rename_instance(client, blueprint.id, "Mine")
    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
        )
    ).scalar_one()
    conv = await _get_or_create_conversation(db, instance, blueprint)
    assert await _title(db, conv.id, w.owner.id) == "Mine"


# --- uniqueness ------------------------------------------------------------------------


async def test_creating_an_automation_with_a_taken_name_is_a_409_naming_it(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        await _own(client, w, "Monday digest")
        clash = await client.post("/api/automations", json=_body(w, "  MONDAY digest "))
        assert clash.status_code == 409
        assert "Monday digest" in clash.json()["detail"]
    async with _client(w.other) as client:
        assert (
            await client.post("/api/automations", json=_body(w, "Monday digest"))
        ).status_code in (
            200,
            201,
        ), "another employee's names are theirs"


async def test_a_rest_rename_to_another_automations_name_is_a_409_and_changes_nothing(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        first = await _own(client, w, "Alpha")
        second = await _own(client, w, "Beta")
        clash = await client.patch(
            f"/api/automations/{second['id']}", json={"display_name": "alpha"}
        )
        assert clash.status_code == 409, clash.text
        assert "Alpha" in clash.json()["detail"]
        again = await client.get(f"/api/automations/{second['id']}")
        assert again.json()["display_name"] == "Beta"
        own_name = await client.patch(
            f"/api/automations/{first['id']}", json={"display_name": "ALPHA"}
        )
        assert own_name.status_code == 200 and own_name.json()["display_name"] == "ALPHA", (
            "a name never clashes with the automation's own"
        )
        blank = await client.patch(f"/api/automations/{first['id']}", json={"display_name": "  "})
        assert blank.status_code == 422
        long_ = await client.patch(
            f"/api/automations/{first['id']}", json={"display_name": "x" * 256}
        )
        assert long_.status_code == 422


async def test_an_instance_rename_clashes_with_an_own_automation_and_a_cleared_one_too(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        await _own(client, w, "Alpha")
        await _enable(client, blueprint.id)
        clash = await _rename_instance(client, blueprint.id, " alpha")
        assert clash.status_code == 409 and "Alpha" in clash.json()["detail"]
        assert (await _rename_instance(client, blueprint.id, "Gamma")).status_code == 200
        await _own(client, w, "Weekly digest")  # the blueprint's own name is free again
        back = await _rename_instance(client, blueprint.id, None)
        assert back.status_code == 409, "clearing is a rename to the blueprint's name"


async def test_the_starter_fallback_numbers_a_taken_name_instead_of_refusing(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        names = []
        for _ in range(3):
            resp = await client.post(
                "/api/automations", json=_body(w, "Untitled automation", suffix_if_taken=True)
            )
            assert resp.status_code in (200, 201), resp.text
            names.append(resp.json()["display_name"])
    assert names == ["Untitled automation", "Untitled automation 2", "Untitled automation 3"]


async def test_existing_duplicates_stay_and_only_a_new_clash_is_refused(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        a = await _own(client, w, "Dup")
        b = await _own(client, w, "Other")
        # Two existing duplicates (no migration cleans them), made directly.
        row = await db.get(Automation, uuid.UUID(b["id"]))
        row.display_name = "Dup"
        await db.flush()
        assert (await client.get(f"/api/automations/{b['id']}")).json()["display_name"] == "Dup"
        moved = await client.patch(
            f"/api/automations/{b['id']}", json={"display_name": "Elsewhere"}
        )
        assert moved.status_code == 200
        refused = await client.patch(f"/api/automations/{b['id']}", json={"display_name": "Dup"})
        assert refused.status_code == 409
        assert a["display_name"] == "Dup"


async def test_the_chat_tools_refuse_a_taken_name_with_a_sentence_the_model_reads(db):
    from pydantic_ai import ModelRetry

    w = await _world(db)
    await _create(db, w, name="Monday digest")
    made = await _create(db, w, name="Other")
    with pytest.raises(ModelRetry) as created:
        await _create(db, w, name="monday DIGEST")
    assert "Monday digest" in str(created.value)
    automation_id = made["automation"]["id"]
    with pytest.raises(ModelRetry) as renamed:
        await _run(
            db, w, "update_my_automation", {"automation_id": automation_id, "name": "Monday digest"}
        )
    assert "Monday digest" in str(renamed.value)
    ok = await _run(
        db, w, "update_my_automation", {"automation_id": automation_id, "name": " Tuesday "}
    )
    assert ok["automation"]["name"] == "Tuesday"


# --- the conversations follow ----------------------------------------------------------


async def _linked(db, instance, user_id, title: str, *, by_hand: bool = False) -> Conversation:
    conv = await create_conversation(db, user_id, title=title)
    conv.title_user_set = by_hand
    instance.conversation_id = conv.id
    await db.flush()
    return conv


async def _delivery_thread(
    db, instance, user_id, title: str, *, by_hand: bool = False
) -> Conversation:
    """A per-run delivery thread of *instance* (run + delivery row), titled *title*."""
    step_id = (
        await db.execute(
            select(AutomationStep.id).where(
                AutomationStep.automation_id == instance.blueprint_id,
                AutomationStep.role == StepRole.DELIVERY,
            )
        )
    ).scalar_one()
    conv = await create_conversation(db, user_id, title=title)
    conv.title_user_set = by_hand
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run)
    await db.flush()
    db.add(AutomationRunDelivery(run_id=run.id, step_id=step_id, conversation_id=conv.id))
    await db.flush()
    return conv


async def test_conversations_follow_a_rename_but_never_one_the_employee_named(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        made = await _own(client, w, "Alpha")
        instance = (
            await db.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == uuid.UUID(made["id"])
                )
            )
        ).scalar_one()
        log = await _linked(db, instance, w.owner.id, "Alpha")
        resp = await client.patch(f"/api/automations/{made['id']}", json={"display_name": "Beta"})
        assert resp.status_code == 200
        assert await _title(db, log.id, w.owner.id) == "Beta"

        by_hand = await _delivery_thread(db, instance, w.owner.id, "Beta", by_hand=True)
        edited = await _delivery_thread(db, instance, w.owner.id, "My own title")
        followed = await _delivery_thread(db, instance, w.owner.id, "Beta")
        await client.patch(f"/api/automations/{made['id']}", json={"display_name": "Gamma"})
        assert await _title(db, by_hand.id, w.owner.id) == "Beta", "a hand-named title is kept"
        assert await _title(db, edited.id, w.owner.id) == "My own title"
        assert await _title(db, followed.id, w.owner.id) == "Gamma", "an untouched thread follows"


async def test_an_admin_rename_follows_for_every_enabler_without_a_name_of_their_own(db):
    w = await _world(db)
    blueprint = await _shared(db, w, name="Weekly digest", users=[w.owner, w.other])
    third = await _user(db)
    from backend.tests.fixtures.persona_access import connect

    await connect(db, third.id, w.p.id)
    threads = {}
    for user in (w.owner, w.other, third):
        async with _client(user) as client:
            await _enable(client, blueprint.id)
    instances = {
        i.user_id: i
        for i in (
            await db.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
            )
        )
        .scalars()
        .all()
    }
    async with _client(w.other) as client:
        await _rename_instance(client, blueprint.id, "Mine")
    for user in (w.owner, w.other, third):
        threads[user.id] = await _linked(
            db, instances[user.id], user.id, "Mine" if user is w.other else "Weekly digest"
        )
    threads["by_hand"] = await _delivery_thread(
        db, instances[third.id], third.id, "Weekly digest", by_hand=True
    )
    admin = await _user(db)
    admin.role = "admin"
    await db.flush()

    await admin_svc.update_blueprint(
        make_actor(admin), blueprint.id, BlueprintAdminPatch(display_name="Renamed digest")
    )

    assert await _title(db, threads[w.owner.id].id, w.owner.id) == "Renamed digest"
    assert await _title(db, threads[w.other.id].id, w.other.id) == "Mine"
    assert await _title(db, threads["by_hand"].id, third.id) == "Weekly digest"


async def test_an_admin_rename_is_never_refused_over_an_employees_names(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        await _own(client, w, "Taken by an employee")
        await _enable(client, blueprint.id)
    admin = await _user(db)
    admin.role = "admin"
    await db.flush()
    out = await admin_svc.update_blueprint(
        make_actor(admin), blueprint.id, BlueprintAdminPatch(display_name="taken by an EMPLOYEE")
    )
    assert out.display_name == "taken by an EMPLOYEE"


# --- the trace -------------------------------------------------------------------------


async def test_an_employees_rename_writes_a_trace_row_with_the_old_and_new_name(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    async with _client(w.owner) as client:
        made = await _own(client, w, "Alpha")
        await client.patch(f"/api/automations/{made['id']}", json={"display_name": "Beta"})
        await _enable(client, blueprint.id)
        await _rename_instance(client, blueprint.id, "Mine")
    await drain_pending_writes()
    rows = (
        (
            await db.execute(
                select(AgentTraceEvent).where(
                    AgentTraceEvent.event_type == TraceEventType.AUTOMATION_RENAMED.value
                )
            )
        )
        .scalars()
        .all()
    )
    by_kind = {r.payload["kind"]: r for r in rows}
    assert by_kind["own"].audit_event_id == uuid.UUID(made["id"])
    assert (by_kind["own"].payload["old_name"], by_kind["own"].payload["new_name"]) == (
        "Alpha",
        "Beta",
    )
    assert by_kind["instance"].audit_event_id == blueprint.id
    assert by_kind["instance"].payload["instance_id"]
    assert (by_kind["instance"].payload["old_name"], by_kind["instance"].payload["new_name"]) == (
        "Weekly digest",
        "Mine",
    )
    assert {r.actor for r in rows} == {"user"}
    assert automations_svc  # the service module is the one the routes call


async def test_a_pure_rename_keeps_the_graph_version_so_an_open_composer_can_still_save(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        made = await _own(client, w, "Alpha")
        renamed = await client.patch(
            f"/api/automations/{made['id']}", json={"display_name": "Beta"}
        )
        assert renamed.status_code == 200
        assert renamed.json()["updated_at"] == made["updated_at"]


# --- renaming an instance back to the shared name ------------------------


async def test_renaming_an_instance_to_the_shared_name_follows_the_blueprint_again(db):
    w = await _world(db)
    blueprint = await _shared(db, w, users=[w.owner])
    admin = await _user(db)
    admin.role = "admin"
    await db.flush()
    async with _client(w.owner) as client:
        await _enable(client, blueprint.id)
        await _rename_instance(client, blueprint.id, "Mine")
        back = await _rename_instance(client, blueprint.id, "  Weekly digest ")
        assert back.status_code == 200 and back.json()["display_name"] == "Weekly digest"
        assert back.json()["display_name_overridden"] is False
        instance = (
            await db.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
            )
        ).scalar_one()
        assert instance.display_name is None, "the shared name is stored as NULL, not pinned"

        await admin_svc.update_blueprint(
            make_actor(admin), blueprint.id, BlueprintAdminPatch(display_name="Renamed digest")
        )
        seen = (await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")).json()
    assert seen["display_name"] == "Renamed digest"


async def test_enabling_a_blueprint_is_never_refused_over_a_name_clash(db):
    """Decision: enable keeps the blueprint's name even when the
    employee already has an automation of that name; a duplicate is allowed, like an admin
    rename's."""
    w = await _world(db)
    blueprint = await _shared(db, w, name="Weekly digest", users=[w.owner])
    async with _client(w.owner) as client:
        await _own(client, w, "weekly DIGEST")
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["display_name"] == "Weekly digest"


async def test_the_blueprint_listing_sorts_by_the_name_the_employee_sees(db):
    w = await _world(db)
    alpha = await _shared(db, w, name="Alpha", users=[w.owner])
    beta = await _shared(db, w, name="Beta", users=[w.owner])
    async with _client(w.owner) as client:
        await _enable(client, alpha.id)
        await _rename_instance(client, alpha.id, "zebra")
        listing = (await client.get("/api/automations/blueprints")).json()
    ours = [b["display_name"] for b in listing if b["id"] in (str(alpha.id), str(beta.id))]
    assert ours == ["Beta", "zebra"]


async def _enablers_with_threads(db, w, blueprint, count: int, title: str) -> list[UUID]:
    from backend.tests.fixtures.persona_access import connect

    instance_ids = []
    for _ in range(count):
        user = await _user(db)
        await connect(db, user.id, w.p.id)
        instance = AutomationInstance(blueprint_id=blueprint.id, user_id=user.id)
        db.add(instance)
        await db.flush()
        conv = await create_conversation(db, user.id, title=title)
        instance.conversation_id = conv.id
        await db.flush()
        instance_ids.append(instance.id)
    return instance_ids


async def _statements_to_follow(db, instance_ids, old: str, new: str) -> tuple[int, int]:
    from sqlalchemy import event

    statements: list[str] = []
    sync_conn = (await db.connection()).sync_connection

    def _count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(sync_conn, "before_cursor_execute", _count)
    try:
        renamed = await follow_rename(db, instance_ids=instance_ids, old_name=old, new_name=new)
    finally:
        event.remove(sync_conn, "before_cursor_execute", _count)
    return len(statements), len(renamed)


async def test_following_a_rename_costs_the_same_statements_for_2_and_20_enablers(db):
    w = await _world(db)
    small = await _shared(db, w, name="Small")
    large = await _shared(db, w, name="Large")
    few = await _enablers_with_threads(db, w, small, 2, "Small")
    many = await _enablers_with_threads(db, w, large, 20, "Large")

    few_count, few_renamed = await _statements_to_follow(db, few, "Small", "Small 2")
    many_count, many_renamed = await _statements_to_follow(db, many, "Large", "Large 2")

    assert (few_renamed, many_renamed) == (2, 20)
    assert few_count == many_count, (few_count, many_count)
    titles = {
        await _title(db, c, u)
        for c, u in (
            await db.execute(
                select(Conversation.id, Conversation.user_id).where(
                    Conversation.id.in_(
                        select(AutomationInstance.conversation_id).where(
                            AutomationInstance.id.in_(many)
                        )
                    )
                )
            )
        ).all()
    }
    assert titles == {"Large 2"}
