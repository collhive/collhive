# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""Secrets minted before a turn pauses, stops or fails.

The harness of ``test_paused_turn_files``: the real ``_process_turn`` run by the real
``InProcessTurnRunner`` over ``FunctionModel``s; only the MCP dispatch (which here also
stashes a secret exactly as ``create_my_automation`` does) and the model resolution are
patched. A secret is sealed onto the turn's prompt the moment it is minted, so whichever reply
ends the turn carries it: the answer after an Approve card or an ``ask_user`` question, the
stopped reply of a Stop or of the 24 hour expiry, the error reply of a pause that cannot be
stored. The value is in none of the frames.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import select, update

from backend.api.chat_pauses import stop_paused_turn
from backend.constants import MESSAGE_SECRET_TTL_SECONDS, TOOL_CONFIRM_EXPIRY_SECONDS
from backend.db.models.conversations import Message
from backend.environments.context import SecretItem, turn_session_owner
from backend.services import message_secrets
from backend.tests.fixtures.chat_queue import queue_runner
from backend.tests.integration import test_ask_user as ask
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,  # noqa: F401 - autouse fixture
    finish,
    prompt_row,
    runner,
    session_factory,
    until,
)
from backend.tests.integration.test_paused_turns import actor_of, start
from backend.tests.integration.test_tool_confirm import (
    TRANSFER,
    Dispatches,
    Planner,
    _restore_default,  # noqa: F401 - autouse fixture
    asked,
    patched,
    reply,
    resumed_with,
    world,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

VALUE = "whsec-PAUSED-TURN-VALUE"


async def _mint(user_id) -> None:
    owner = turn_session_owner.get()
    assert owner is not None and owner.conversation_id is not None
    await message_secrets.stash(
        owner.conversation_id,
        user_id,
        [SecretItem(id=uuid4(), label="Webhook secret for X", value=VALUE, url="https://m/x")],
    )


class Minting(Dispatches):
    """get_balance stands in for create_my_automation: it mints a secret."""

    def __init__(self, user_id) -> None:
        super().__init__()
        self.user_id = user_id

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        if tool_name == "get_balance":
            await _mint(self.user_id)
        return await super().call_tool(base_url, server_name, tool_name, arguments, **kwargs)


PLAN = [("get_balance", {}), ("transfer", TRANSFER)]


async def rows(maker, conv_id):
    async with maker() as s:
        return (
            await s.execute(
                select(
                    Message.role,
                    Message.secret_items,
                    Message.secret_items_expires_at,
                    Message.sequence,
                )
                .where(Message.conversation_id == conv_id)
                .order_by(Message.sequence)
            )
        ).all()


def assert_adopted_by_the_reply(stored) -> None:
    """The prompt no longer holds them; the assistant reply does, with its expiry."""
    prompt, reply_row = stored[0], stored[-1]
    assert prompt.role == "user" and prompt.secret_items is None
    assert reply_row.role == "assistant" and reply_row.secret_items is not None
    assert reply_row.secret_items_expires_at is not None
    assert VALUE.encode() not in bytes(reply_row.secret_items)


async def revealed(maker, user, conv_id, message_id, frame_items) -> str:
    [item] = frame_items
    assert item["label"] == "Webhook secret for X" and "value" not in item
    got = await message_secrets.reveal(user.id, conv_id, message_id, item["id"])
    return got.value


@pytest.mark.asyncio
async def test_a_secret_minted_before_another_asking_card_is_in_the_answer_after_approve(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    # At the pause the secret is already durable: sealed on the prompt, not yet expiring.
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.secret_items is not None and prompt.secret_items_expires_at is None
    assert VALUE.encode() not in bytes(prompt.secret_items)

    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    [response] = resumed.of_type("response")
    assert VALUE not in json.dumps(response)
    stored = await rows(session_factory, conv.id)
    assert_adopted_by_the_reply(stored)
    async with session_factory() as s:
        msg_id = (
            await s.execute(
                select(Message.id).where(
                    Message.conversation_id == conv.id, Message.role == "assistant"
                )
            )
        ).scalar_one()
    assert await revealed(session_factory, w.user, conv.id, msg_id, response["secrets"]) == VALUE
    # The replayed result was not dispatched again: minted once.
    assert dispatches.calls == [("get_balance", {}), ("transfer", TRANSFER)]


@pytest.mark.asyncio
async def test_a_secret_minted_before_a_card_is_in_the_stopped_reply_after_stop(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    frames = await stop_paused_turn(runner, actor_of(w.user), conv.id)
    await finish(runner)
    assert frames[0]["code"] == "stopped"
    assert len(frames[0]["secrets"]) == 1 and VALUE not in json.dumps(frames)
    assert_adopted_by_the_reply(await rows(session_factory, conv.id))


@pytest.mark.asyncio
async def test_a_secret_minted_before_a_pause_that_cannot_be_stored_is_in_the_error_reply(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    p1, p2 = patched(planner, dispatches)
    with p1, p2, patch("backend.api.chat.pause_turn_attempt", AsyncMock(return_value=False)):
        start(runner, session_factory, w.user, conv.id, viewer)
        await until(lambda: viewer.of_type("error") != [])
        await finish(runner)
    [error] = viewer.of_type("error")
    assert len(error["secrets"]) == 1 and VALUE not in json.dumps(error)
    assert_adopted_by_the_reply(await rows(session_factory, conv.id))


@pytest.mark.asyncio
async def test_a_secret_minted_before_ask_user_is_in_the_answer_after_the_answer(
    session_factory, runner
):
    user, conv = await ask.ask_world(session_factory)

    class AskMinting(ask.Dispatches):
        async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
            await _mint(user.id)
            return await super().call_tool(base_url, server_name, tool_name, arguments, **kwargs)

    viewer, asker, dispatches = Viewer(), ask.Asker(), AskMinting()
    card = await ask.asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.secret_items is not None  # durable while the question waits
    resumed = await ask.resumed_with(
        runner,
        session_factory,
        user,
        ask.reply(card["request_id"], ["Contract B"]),
        asker,
        dispatches,
    )
    [response] = resumed.of_type("response")
    assert len(response["secrets"]) == 1 and VALUE not in json.dumps(response)
    assert_adopted_by_the_reply(await rows(session_factory, conv.id))


@pytest.mark.asyncio
async def test_a_secret_minted_before_a_card_survives_the_expiry_of_the_paused_turn(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
    later = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS + 60)
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        sweeper = queue_runner(runner)
        assert await sweeper.sweep_expired_tool_confirms(later) == 1
        await sweeper.claim_available()
        await until(lambda: planner.returns != [])
        await finish(runner)
    assert_adopted_by_the_reply(await rows(session_factory, conv.id))


async def _backdate_prompt(maker, conv_id, **extra) -> None:
    async with maker() as s:
        await s.execute(
            update(Message)
            .where(Message.conversation_id == conv_id, Message.role == "user")
            .values(
                created_at=Message.created_at
                - timedelta(seconds=MESSAGE_SECRET_TTL_SECONDS + 3600),
                **extra,
            )
        )
        await s.commit()


async def _store_reply(maker, user, conv_id, *, prompt_id):
    from backend.services._conversations_persistence import (
        load_conversation_owned_by,
        persist_assistant_message,
    )

    async with maker() as s:
        conv = await load_conversation_owned_by(s, conv_id, user.id)
        msg = await persist_assistant_message(s, conv, "ok", prompt_id=prompt_id)
        return msg, await message_secrets.read_public(s, msg, user.id)


@pytest.mark.asyncio
async def test_a_paused_turns_stash_survives_the_sweep_however_old_the_prompt_is(
    session_factory, runner
):
    """A desktop or soft-limit pause never expires, and a Retry / Continue reuses an old
    prompt: the sweep never clears the stash of a turn that is paused, queued or running."""
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    await _backdate_prompt(session_factory, conv.id)  # older than the TTL, still paused
    assert await message_secrets.expire() == 0
    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    [response] = resumed.of_type("response")
    assert len(response["secrets"]) == 1
    assert_adopted_by_the_reply(await rows(session_factory, conv.id))


@pytest.mark.asyncio
async def test_a_retry_of_an_old_prompt_still_adopts_its_new_stash(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    # As a Retry leaves it: an old prompt, its turn running with a live heartbeat.
    await _backdate_prompt(
        session_factory,
        conv.id,
        turn_status="running",
        heartbeat_at=sa.func.now(),
        turn_checkpoint=None,
    )
    assert await message_secrets.expire() == 0
    prompt = await prompt_row(session_factory, conv.id)
    _msg, (items, gone) = await _store_reply(session_factory, w.user, conv.id, prompt_id=prompt.id)
    assert len(items) == 1 and gone is False
    await finish(runner)


@pytest.mark.asyncio
async def test_a_swept_stash_leaves_a_marker_the_eventual_reply_turns_into_unavailable(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert await message_secrets.expire() == 0  # fresh: kept
    # The turn is over (or dead) and nothing adopted the stash, a day ago.
    await _backdate_prompt(session_factory, conv.id, turn_status="ended", turn_checkpoint=None)
    assert await message_secrets.expire() == 1
    assert await message_secrets.pending_count(conv.id, w.user.id) == 0
    prompt = await prompt_row(session_factory, conv.id)
    _msg, (items, gone) = await _store_reply(session_factory, w.user, conv.id, prompt_id=prompt.id)
    assert items == [] and gone is True  # "Secret no longer available", never nothing
    await finish(runner)


@pytest.mark.asyncio
async def test_a_delivery_landing_while_a_turn_is_paused_adopts_nothing(session_factory, runner):
    """A reply that answers no prompt (an automation's delivery in a single-mode thread)
    adopts nothing; the turn's own reply later does."""
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Minting(w.user.id)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    delivery, (items, gone) = await _store_reply(session_factory, w.user, conv.id, prompt_id=None)
    assert items == [] and gone is False and delivery.secret_items is None
    assert await message_secrets.pending_count(conv.id, w.user.id) == 1  # still the turn's
    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    assert len(resumed.of_type("response")[0]["secrets"]) == 1
    stored = await rows(session_factory, conv.id)
    holders = [r.sequence for r in stored if r.secret_items is not None]
    assert holders == [stored[-1].sequence] and stored[-1].role == "assistant"


@pytest.mark.asyncio
async def test_a_secret_minted_before_stop_while_the_answer_streams_is_in_the_cut_off_reply(
    session_factory, runner
):
    import asyncio

    from backend.agents.llm import _text_chunk_cb
    from backend.tests.integration.test_detached_turns import start as start_turn
    from backend.tests.integration.test_failed_turn_persistence import (
        _make_conversation,
        _make_user,
        _patched_supervisor,
    )
    from backend.turns import TurnAddress

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _mint(user.id)  # the tool minted it, then the final answer starts streaming
        await _text_chunk_cb.get()("Your webhook is ready. ")
        wrote.set()
        await asyncio.sleep(60)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start_turn(runner, session_factory, user, conv.id, viewer)
        await wrote.wait()
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)
    [response] = viewer.of_type("response")
    assert response["cut_off_reason"] == "stopped"
    assert len(response["secrets"]) == 1 and VALUE not in json.dumps(viewer.frames)
    stored = await rows(session_factory, conv.id)
    assert_adopted_by_the_reply(stored)
