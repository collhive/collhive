# ruff: noqa: F811 - the shared fixtures are imported by name
"""The reveal box's secret channel.

Covered: creating a webhook automation by tool hands BOTH one-time secrets (the inbound
trigger secret, the delivery signing secret) to the turn (stashed on its prompt, durable) and
never to the model;
the value is in none of the tool result, the model's context, the answer, the trace rows or
the audit step rows; stored sealed with the answer; the owner reveals it, anyone else gets a
404; dismiss clears it; the 24 hour purge clears it; a reload reads "no longer available".
"""

from __future__ import annotations

import hashlib
import json
import logging
import types
from datetime import UTC, datetime, timedelta
from socket import AF_INET, IPPROTO_TCP, SOCK_STREAM
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select, text, update

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.automations import delivery_webhook as delivery_webhook_mod
from backend.builtin_tools.registry import REGISTRY
from backend.db.constants import AutomationBlockKind, AutomationBlockSubtype, BuiltinTool
from backend.db.models.automations import AutomationTriggerWebhook
from backend.db.models.conversations import Message
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.tenant import TenantConfig
from backend.environments.context import SecretItem, SessionOwner, session_owner
from backend.main import create_app
from backend.services import automations as automations_svc
from backend.services import message_secrets
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_builtin_automation_tools import _CRON
from backend.tests.integration.test_builtin_skill_tools import (  # noqa: F401 - fixtures
    W,
    _retry_text,
    _run,
    _turn,
    _world,
    db,
)
from backend.tests.integration.test_environment_sessions_persona import _call, _script
from backend.tests.integration.test_own_automation_persona import _block

pytestmark = pytest.mark.asyncio

_TARGET = "https://hooks.example.com/collhive"


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    fake = types.SimpleNamespace(
        getaddrinfo=lambda host, port, proto=None: [
            (AF_INET, SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
        IPPROTO_TCP=IPPROTO_TCP,
    )
    monkeypatch.setattr(delivery_webhook_mod, "socket", fake)


async def _public_url(db) -> None:
    if (await db.execute(select(TenantConfig))).scalar_one_or_none() is None:
        db.add(
            TenantConfig(
                tenant_name="Test", app_display_name="Test", public_url="https://collhive.test"
            )
        )
        await db.flush()


async def _hooks(db) -> tuple:
    trigger = await _block(
        db, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.WEBHOOK, name="hook"
    )
    delivery = await _block(
        db, AutomationBlockKind.DELIVERY, AutomationBlockSubtype.WEBHOOK, name="hookd"
    )
    return trigger, delivery


def _args(w: W, trigger, delivery, **extra) -> dict:
    args = {
        "name": "Daily digest",
        "action_block_id": str(w.b0.id),
        "trigger_block_id": str(trigger.id),
        "delivery_block_id": str(delivery.id),
        "delivery_target_url": _TARGET,
    }
    args.update(extra)
    return args


class Minted:
    """What a turn's creates stashed on its prompt, read back (values included, for the tests)."""

    def __init__(self, conv, secrets):
        self.conv = conv
        self.secrets = secrets


async def _prompt_id(db, conv) -> UUID:
    return (
        await db.execute(
            select(Message.id)
            .where(Message.conversation_id == conv.id, Message.role == "user")
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).scalar_one()


async def _new_turn(db, w: W):
    conv = await create_conversation(db, w.owner.id)
    await persist_user_message(db, conv, "set up a webhook automation")
    return conv


async def _minted(db, w: W, conv) -> Minted:
    prompt = await message_secrets._turn_prompt(db, conv.id)
    rows = await message_secrets._pending_rows(db, [prompt], w.owner.id)
    return Minted(
        conv,
        [
            SecretItem(
                id=UUID(r["id"]),
                label=r["label"],
                value=r["value"],
                url=r.get("url"),
                auth_mode=r.get("auth_mode"),
                signature_header=r.get("signature_header"),
            )
            for r in rows
        ],
    )


async def _create_with_collector(db, w: W, args: dict) -> tuple[dict, Minted]:
    conv = await _new_turn(db, w)
    with session_owner(SessionOwner(conversation_id=conv.id)):
        result = await _run(db, w, "create_my_automation", args)
    return result, await _minted(db, w, conv)


async def _stored_reply(db, w: W, minted: Minted):
    """The reply that ends the turn: it adopts what the turn stashed."""
    reply = await persist_assistant_message(
        db,
        minted.conv,
        "Done. Reveal the secrets below.",
        prompt_id=await _prompt_id(db, minted.conv),
    )
    return minted.conv, reply


def _client(user) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _url(conv, reply, secret_id) -> str:
    return f"/api/conversations/{conv.id}/messages/{reply.id}/secrets/{secret_id}"


# --- the handler hands the secrets to the box, never to the model ----------


async def test_a_webhook_create_hands_both_secrets_to_the_collector_and_not_to_the_result(db):
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    result, collector = await _create_with_collector(db, w, _args(w, trigger, delivery))

    assert result["status"] == "created" and result["secrets_shown"] == 2
    assert [s.label for s in collector.secrets] == [
        "Webhook secret for Daily digest",
        "Delivery signing secret for Daily digest",
    ]
    inbound, outbound = collector.secrets
    assert inbound.url and inbound.url.startswith("https://collhive.test/")
    assert result["webhook_urls"] == [inbound.url]  # not secret: the model may repeat it
    assert outbound.auth_mode  # how the receiver verifies the signature
    assert inbound.value and outbound.value and inbound.value != outbound.value
    # The inbound secret is the real one: its hash is what authenticates a call.
    row = (await db.execute(select(AutomationTriggerWebhook))).scalars().all()[-1]
    if row.secret_hash is not None:
        assert row.secret_hash == hashlib.sha256(inbound.value.encode()).hexdigest()
    rendered = json.dumps(result)
    for item in collector.secrets:
        assert item.value not in rendered
        assert item.value not in repr(item)  # repr hides it
    assert "reveal box" in result["note"]


async def test_a_trigger_only_webhook_has_one_secret_and_a_delivery_only_one_too(db):
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    out, only_trigger = await _create_with_collector(
        db,
        w,
        {
            "name": "T",
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
    )
    assert out["secrets_shown"] == 1 and len(only_trigger.secrets) == 1
    out, only_delivery = await _create_with_collector(
        db,
        w,
        {
            "name": "D",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(delivery.id),
            "delivery_target_url": _TARGET,
        },
    )
    assert out["secrets_shown"] == 1 and len(only_delivery.secrets) == 1
    assert only_delivery.secrets[0].label.startswith("Delivery signing secret")
    assert "webhook_urls" in out and out["webhook_urls"] == []


async def test_a_scheduled_create_mints_no_secret(db):
    w = await _world(db)
    result, collector = await _create_with_collector(
        db,
        w,
        {
            "name": "S",
            "schedule": _CRON,
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
    )
    assert "secrets_shown" not in result and collector.secrets == []


async def test_webhook_arguments_are_checked_before_anything_is_created(db):
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    # A webhook trigger takes no schedule.
    text_ = await _retry_text(
        db, w, "create_my_automation", _args(w, trigger, delivery, schedule=_CRON)
    )
    assert "no schedule" in text_
    # A webhook delivery needs its URL.
    bad = _args(w, trigger, delivery)
    del bad["delivery_target_url"]
    assert "delivery_target_url is required" in await _retry_text(
        db, w, "create_my_automation", bad
    )
    # A scheduled trigger needs one.
    assert "schedule is required" in await _retry_text(
        db,
        w,
        "create_my_automation",
        {
            "name": "x",
            "action_block_id": str(w.b0.id),
            "trigger_block_id": str(w.trigger.id),
            "delivery_block_id": str(w.delivery.id),
        },
    )
    # No collector (no answer to put a box under): refused, nothing created.
    assert "Automations screen" in await _retry_text(
        db, w, "create_my_automation", _args(w, trigger, delivery)
    )
    assert await automations_svc.list_automations(w.owner.id) == []


async def test_the_default_block_is_still_the_schedule_and_the_chat(db):
    w = await _world(db)
    await _hooks(db)  # webhook blocks exist too: an unnamed pick must not choose one
    out = await _run(
        db,
        w,
        "create_my_automation",
        {"name": "Plain", "schedule": _CRON, "action_block_id": str(w.b0.id)},
    )
    assert out["automation"]["trigger"] == "scheduled"


async def test_it_is_not_a_model_tool_and_has_no_registry_entry_of_its_own():
    assert not [t for t in REGISTRY if "secret" in t.value]
    assert "secret" not in {t.value for t in BuiltinTool}


# --- the value is in none of the records ----------


async def test_the_secret_value_is_in_no_record_the_model_or_the_answer(db, caplog):
    caplog.set_level(logging.DEBUG)  # every logger, every level, for the whole turn
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    model, seen = _script(
        _call("create_my_automation", **_args(w, trigger, delivery)),
        ModelResponse(parts=[TextPart("Created. Use Reveal in the box below.")]),
    )
    conv = await _new_turn(db, w)
    with session_owner(SessionOwner(conversation_id=conv.id)):
        result, audit_id, _ = await _turn(db, w, model)
    collector = await _minted(db, w, conv)
    assert len(collector.secrets) == 2
    values = [s.value for s in collector.secrets]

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
    assert steps and events
    conv, reply = await _stored_reply(db, w, collector)
    # The whole of every place a value could land: the model's context (everything it was
    # sent), the run's result and calls, the trace and audit rows (whole tables, as text),
    # the stored answer.
    haystacks = {
        "model context": str(seen),
        "result": str(result),
        "calls": str([(c.arguments, c.result) for c in result.calls])
        if hasattr(result.calls[0], "result")
        else str(result.calls),
        "trace rows": str([e.payload for e in events]),
        "audit steps": str([(s.arguments, s.response_summary) for s in steps]),
        "trace table": str(
            (await db.execute(text("SELECT payload::text FROM audit_trace_events"))).all()
        ),
        "audit steps table": str(
            (
                await db.execute(
                    text("SELECT arguments::text, response_summary FROM audit_tool_call_steps")
                )
            ).all()
        ),
        "answer": "Created. Use Reveal in the box below.",
    }
    for where, haystack in haystacks.items():
        for value in values:
            assert value not in haystack, f"a secret value leaked into the {where}"
    # Nor in a log record (message, formatted args or traceback), at any level.
    await message_secrets.reveal(w.owner.id, conv.id, reply.id, collector.secrets[0].id)
    logged = caplog.text + "".join(f"{r.getMessage()}{r.args}{r.exc_text}" for r in caplog.records)
    for value in values:
        assert value not in logged, "a secret value leaked into the logs"
    # What IS recorded: that secrets were shown, a count.
    assert any("secrets_shown" in str(s.response_summary) for s in steps)
    # Stored sealed: the column holds ciphertext, not the value.
    stored = (await db.execute(select(Message.secret_items).where(Message.id == reply.id))).one()[0]
    assert stored is not None
    for value in values:
        assert value.encode() not in bytes(stored)


# --- storage, reveal, dismiss, expiry ----------


async def _stored(db):
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    _, collector = await _create_with_collector(db, w, _args(w, trigger, delivery))
    conv, reply = await _stored_reply(db, w, collector)
    return w, conv, reply, collector.secrets


async def test_the_owner_reveals_a_secret_and_the_frame_and_reload_never_carry_it(db):
    w, conv, reply, items = await _stored(db)
    async with _client(w.owner) as client:
        got = await client.get(_url(conv, reply, items[0].id))
        assert got.status_code == 200
        assert got.json() == {"id": str(items[0].id), "value": items[0].value}
        assert got.headers["cache-control"] == "no-store"
        # The second one, too: both secrets are handled.
        assert (await client.get(_url(conv, reply, items[1].id))).json()["value"] == items[1].value
        # A reload: ids and labels, never a value.
        detail = await client.get(f"/api/conversations/{conv.id}")
    assert detail.status_code == 200
    body = detail.text
    for item in items:
        assert item.value not in body
    mine = next(m for m in detail.json()["messages"] if m["id"] == str(reply.id))
    assert [s["label"] for s in mine["secrets"]] == [i.label for i in items]
    assert mine["secrets_unavailable"] is False
    assert all("value" not in s for s in mine["secrets"])
    # The frame's form: id, label and details, no value.
    assert all("value" not in s.model_dump() for s in message_secrets.public(items))


async def test_another_user_gets_a_404_for_reveal_and_dismiss(db):
    w, conv, reply, items = await _stored(db)
    async with _client(w.other) as client:
        assert (await client.get(_url(conv, reply, items[0].id))).status_code == 404
        assert (await client.delete(_url(conv, reply, items[0].id))).status_code == 404
    async with _client(w.owner) as client:
        # Still there for the owner, after the other's refused dismiss.
        assert (await client.get(_url(conv, reply, items[0].id))).status_code == 200
        # An unknown secret id and a wrong conversation are the same 404.
        import uuid

        assert (await client.get(_url(conv, reply, uuid.uuid4()))).status_code == 404
        other_conv = await create_conversation(db, w.owner.id)
        wrong = f"/api/conversations/{other_conv.id}/messages/{reply.id}/secrets/{items[0].id}"
        assert (await client.get(wrong)).status_code == 404


async def test_dismiss_clears_one_secret_then_the_box(db):
    w, conv, reply, items = await _stored(db)
    async with _client(w.owner) as client:
        assert (await client.delete(_url(conv, reply, items[0].id))).status_code == 204
        assert (await client.get(_url(conv, reply, items[0].id))).status_code == 404
        assert (await client.get(_url(conv, reply, items[1].id))).status_code == 200
        mine = lambda d: next(m for m in d["messages"] if m["id"] == str(reply.id))  # noqa: E731
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
        assert [s["id"] for s in mine(detail)["secrets"]] == [str(items[1].id)]
        # Dismissing again is fine; dismissing the last one clears the blob.
        assert (await client.delete(_url(conv, reply, items[0].id))).status_code == 204
        assert (await client.delete(_url(conv, reply, items[1].id))).status_code == 204
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
    assert mine(detail)["secrets"] == [] and mine(detail)["secrets_unavailable"] is True
    stored = (await db.execute(select(Message.secret_items).where(Message.id == reply.id))).one()[0]
    assert stored is None


async def test_the_purge_clears_secrets_past_24_hours_and_only_those(db):
    w, conv, reply, items = await _stored(db)
    # Held for a day from the answer.
    expires = (
        await db.execute(select(Message.secret_items_expires_at).where(Message.id == reply.id))
    ).one()[0]
    assert timedelta(hours=23, minutes=55) < expires - datetime.now(UTC) <= timedelta(hours=24)
    fresh = await message_secrets.expire()
    assert fresh == 0
    assert (await message_secrets.reveal(w.owner.id, conv.id, reply.id, items[0].id)).value
    await db.execute(
        update(Message)
        .where(Message.id == reply.id)
        .values(secret_items_expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db.flush()
    # Past its day, a reveal is refused even before the housekeeping pass has run.
    async with _client(w.owner) as client:
        assert (await client.get(_url(conv, reply, items[0].id))).status_code == 404
    assert await message_secrets.expire() == 1
    stored = (await db.execute(select(Message.secret_items).where(Message.id == reply.id))).one()[0]
    assert stored is None
    async with _client(w.owner) as client:
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
    mine = next(m for m in detail["messages"] if m["id"] == str(reply.id))
    assert mine["secrets"] == [] and mine["secrets_unavailable"] is True


async def test_a_message_without_secrets_reads_as_no_box(db):
    w = await _world(db)
    conv = await create_conversation(db, w.owner.id)
    await persist_user_message(db, conv, "hi")
    reply = await persist_assistant_message(db, conv, "hello")
    async with _client(w.owner) as client:
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
    mine = next(m for m in detail["messages"] if m["id"] == str(reply.id))
    assert mine["secrets"] == [] and mine["secrets_unavailable"] is False


async def test_secret_items_repr_never_prints_the_value():
    item = SecretItem(id=__import__("uuid").uuid4(), label="L", value="TOP-SECRET-VALUE")
    assert "TOP-SECRET-VALUE" not in repr(item)


# --- the box cap, a late failure, the description ----------


async def test_a_create_that_would_overflow_the_box_is_refused_before_it_is_made(db):
    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    conv = await _new_turn(db, w)
    filler = [SecretItem(id=uuid4(), label=f"L{i}", value=f"v{i}") for i in range(7)]
    await message_secrets.stash(conv.id, w.owner.id, filler)
    with session_owner(SessionOwner(conversation_id=conv.id)):
        text_ = await _retry_text(db, w, "create_my_automation", _args(w, trigger, delivery))
        assert "box is full" in text_ and "Nothing was created" in text_
        assert await automations_svc.list_automations(w.owner.id) == []
        # One more still fits (7 + 1 = 8): the trigger only.
        out = await _run(
            db,
            w,
            "create_my_automation",
            {
                "name": "T",
                "action_block_id": str(w.b0.id),
                "trigger_block_id": str(trigger.id),
                "delivery_block_id": str(w.delivery.id),
            },
        )
    assert out["secrets_shown"] == 1
    assert await message_secrets.pending_count(conv.id, w.owner.id) == 8
    with pytest.raises(message_secrets.BoxFullError):
        await message_secrets.stash(conv.id, w.owner.id, filler[:1])


async def test_a_failure_after_the_create_keeps_the_secrets_and_says_it_was_created(
    db, monkeypatch
):
    from backend.builtin_tools import my_automations
    from backend.services.errors import NotFoundError

    w = await _world(db)
    await _public_url(db)
    trigger, delivery = await _hooks(db)
    conv = await _new_turn(db, w)

    async def boom(*_a, **_k):
        raise NotFoundError("gone")

    monkeypatch.setattr(my_automations, "_asking", boom)
    with session_owner(SessionOwner(conversation_id=conv.id)):
        text_ = await _retry_text(db, w, "create_my_automation", _args(w, trigger, delivery))
    [made] = await automations_svc.list_automations(w.owner.id)
    assert "WAS created" in text_ and str(made.id) in text_ and "do not create it again" in text_
    assert "No automation with that id" not in text_
    # The secrets were made durable first, so the reply that ends the turn still shows them.
    assert await message_secrets.pending_count(conv.id, w.owner.id) == 2
    reply = await persist_assistant_message(db, conv, "ok", prompt_id=await _prompt_id(db, conv))
    items, _gone = await message_secrets.read_public(db, reply, w.owner.id)
    assert len(items) == 2


async def test_the_tool_descriptions_do_not_call_webhooks_unavailable():
    for tool in (BuiltinTool.LIST_MY_AUTOMATIONS, BuiltinTool.CREATE_MY_AUTOMATION):
        assert "unavailable" not in REGISTRY[tool].description
        assert "cannot be created here" not in REGISTRY[tool].description


async def test_adoption_sees_a_stash_written_by_another_session_after_the_prompt_was_loaded(db):
    """The turn's session loads its prompt before a tool stashes (in a session of its own):
    the reply's adoption must read the stash, not the stale copy (found by the web e2e)."""
    w = await _world(db)
    conv = await _new_turn(db, w)
    [prompt] = (
        (
            await db.execute(
                select(Message).where(Message.conversation_id == conv.id, Message.role == "user")
            )
        )
        .scalars()
        .all()
    )
    assert prompt.secret_items is None  # loaded, and cached in this session
    blob = await message_secrets.seal(
        db, [SecretItem(id=uuid4(), label="L", value="v-other-session")], w.owner.id
    )
    # Written behind this session's back, as the stash's own session does.
    await db.execute(
        update(Message)
        .where(Message.id == prompt.id)
        .values(secret_items=blob)
        .execution_options(synchronize_session=False)
    )
    reply = await persist_assistant_message(db, conv, "done", prompt_id=prompt.id)
    items, _gone = await message_secrets.read_public(db, reply, w.owner.id)
    assert [i.label for i in items] == ["L"]
