"""Automations deliver the files a step writes to ``/work/out``: they are stored with the run's
output (the
monitoring thread's message) and copied onto the chat delivery's message, as
sandbox outputs the owner downloads through the same route as a chat reply's
files — under the bounds of one step.

Real Postgres and the real scheduler batch (``_claim_and_run_batch``) like
``test_automation_engine_swap.py``, whose builders this reuses; only the
step's model call is replaced by one that "delivers" files the way the
environment dispatch does (into the step's collector).
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.automations.scheduler import _claim_and_run_batch
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AttachmentOrigin,
    AutomationBlockKind,
    AutomationStatus,
)
from backend.db.models.automations import AutomationRunDelivery
from backend.db.models.conversations import Message, MessageAttachment
from backend.environments.context import DeliveredFile, run_output_files, turn_output_collector
from backend.services import conversations as conversations_svc
from backend.tests.integration.test_automation_engine_swap import (  # noqa: F401 - module fixtures
    _fetch_user_conversation_ids,
    _get_seeded_block,
    _make_graph_automation,
    _make_user_committed,
    _refresh_automation,
    seeded_blocks,
    webhook_delivery_block_id,
)

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_RUNNER = "backend.automations.runner"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
CSV = b"a,b\n1,2\n"


def _delivering(*files: DeliveredFile, response: str = "Report attached."):
    async def run(**kwargs):
        collector = turn_output_collector.get()
        assert collector is not None, "the step has no output collector"
        assert run_output_files.get() is not None, "the run has no file registry"
        collector.files.extend(files)
        return SupervisorResult(response=response, persona_name="email")

    return AsyncMock(side_effect=run)


async def _messages_with_files(maker, conversation_id):
    async with maker() as db:
        rows = (
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conversation_id, Message.role == "assistant")
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        out = []
        for m in rows:
            atts = (
                (
                    await db.execute(
                        select(MessageAttachment)
                        .where(MessageAttachment.message_id == m.id)
                        .order_by(MessageAttachment.created_at)
                    )
                )
                .scalars()
                .all()
            )
            out.append((m, list(atts)))
        return out


@pytest.mark.asyncio
async def test_a_runs_output_files_go_with_the_monitoring_message_and_the_chat_delivery(
    session_factory,
):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    with patch(
        f"{_RUNNER}.run_free_prompt_step",
        _delivering(
            DeliveredFile("chart.png", "image/png", PNG), DeliveredFile("d.csv", "text/csv", CSV)
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    monitoring = await _messages_with_files(session_factory, refreshed.conversation_id)
    [(monitoring_msg, monitoring_files)] = monitoring
    assert [(a.filename, a.media_type, a.origin) for a in monitoring_files] == [
        ("chart.png", "image/png", AttachmentOrigin.SANDBOX_OUTPUT.value),
        ("d.csv", "text/csv", AttachmentOrigin.SANDBOX_OUTPUT.value),
    ]

    delivery_ids = (await _fetch_user_conversation_ids(session_factory, user.id)) - {
        refreshed.conversation_id
    }
    [delivery_id] = delivery_ids
    [(delivery_msg, delivery_files)] = await _messages_with_files(session_factory, delivery_id)
    assert [(a.filename, a.media_type, a.byte_size, a.origin) for a in delivery_files] == [
        ("chart.png", "image/png", len(PNG), AttachmentOrigin.SANDBOX_OUTPUT.value),
        ("d.csv", "text/csv", len(CSV), AttachmentOrigin.SANDBOX_OUTPUT.value),
    ]
    # Copies, not shared rows: deleting one thread never deletes the other's file.
    assert {a.id for a in delivery_files}.isdisjoint({a.id for a in monitoring_files})
    assert {a.object_key for a in delivery_files}.isdisjoint(
        {a.object_key for a in monitoring_files}
    )
    # The delivery is recorded for the run, as before.
    async with session_factory() as db:
        assert (await db.execute(select(AutomationRunDelivery))).scalars().first() is not None

    # The owner downloads the delivered bytes through the same read as a chat reply's.
    for message, atts in ((monitoring_msg, monitoring_files), (delivery_msg, delivery_files)):
        conv_id = message.conversation_id
        png = next(a for a in atts if a.filename == "chart.png")
        download = await conversations_svc.read_attachment_for_download(user.id, conv_id, png.id)
        assert download.data == PNG and download.media_type == "image/png"
        # ... and nobody else does.
        stranger = await _make_user_committed(session_factory)
        with pytest.raises(Exception, match="not found"):
            await conversations_svc.read_attachment_for_download(stranger.id, conv_id, png.id)


@pytest.mark.asyncio
async def test_a_run_without_output_files_stores_none(session_factory):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    with patch(f"{_RUNNER}.run_free_prompt_step", _delivering()):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    [(_, files)] = await _messages_with_files(session_factory, refreshed.conversation_id)
    assert files == []
    for conv_id in await _fetch_user_conversation_ids(session_factory, user.id):
        assert all(atts == [] for _, atts in await _messages_with_files(session_factory, conv_id))


@pytest.mark.asyncio
async def test_each_run_has_its_own_files(session_factory):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    seen_registries: list[object] = []

    async def run(**kwargs):
        seen_registries.append(run_output_files.get())
        turn_output_collector.get().files.append(DeliveredFile("r.csv", "text/csv", CSV))
        return SupervisorResult(response="ok", persona_name="email")

    with patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=run)):
        await _claim_and_run_batch(db_factory=session_factory)

    assert len(seen_registries) == 1 and seen_registries[0] is not None
    assert run_output_files.get() is None  # reset when the run ended


def test_the_run_file_registry_attaches_each_file_once_per_delivery_step():
    from backend.environments.context import RunFile, RunOutputFiles

    registry = RunOutputFiles()
    step_a, step_b = uuid.uuid4(), uuid.uuid4()
    first = RunFile(uuid.uuid4(), "1.csv")
    registry.add([first])
    assert registry.pending_for(step_a) == [first]
    registry.mark_delivered(step_a, [first])
    assert registry.pending_for(step_a) == []
    assert registry.pending_for(step_b) == [first]  # another delivery step still owes it
    second = RunFile(uuid.uuid4(), "2.csv")
    registry.add([second])
    assert registry.pending_for(step_a) == [second]


@pytest.mark.asyncio
async def test_files_a_failed_step_delivered_go_with_the_runs_failure_message(
    session_factory,
):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    async def run(**kwargs):
        turn_output_collector.get().files.append(DeliveredFile("partial.csv", "text/csv", CSV))
        raise RuntimeError("the model broke after the tool delivered a file")

    with patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=run)):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR
    # The run's failure message (which thread it lands in depends on the failure:
    # a generic one goes to a delivery thread) carries the files.
    attached = []
    for conv_id in await _fetch_user_conversation_ids(session_factory, user.id):
        for _, atts in await _messages_with_files(session_factory, conv_id):
            attached.extend(atts)
    assert [(a.filename, a.origin) for a in attached] == [
        ("partial.csv", AttachmentOrigin.SANDBOX_OUTPUT.value)
    ]


@pytest.mark.asyncio
async def test_a_file_a_service_tool_sends_in_a_step_is_stored_on_the_run_and_its_delivery(
    session_factory,
):
    """A service's ``context.send_file`` reaches the step's collector
    through the real dispatch (its result document is parsed, validated and
    delivered), so the run log and the chat delivery carry it like a file an
    environment wrote to ``/work/out``."""
    import base64
    from types import SimpleNamespace

    from backend.environments import service_dispatch as sd
    from backend.sandbox_runner.schemas import CallResponse
    from backend.services.mcp_credentials import ServiceIdentity
    from backend.services.service_containers import ServiceCallInfo, ServiceToolSpec

    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    document = (
        '{"ok":true,"result":{"rows":1},"logs":[],"files":[{"name":"report.csv","content_type":"text/csv","data":"'
        + base64.b64encode(CSV).decode()
        + '"}]}\n'
    )
    response = CallResponse(
        outcome="completed", exit_code=0, stdout=document, stderr="", duration_seconds=0.1
    )
    info = ServiceCallInfo(
        service_id=uuid.uuid4(),
        display_name="Reports",
        enabled=True,
        runtime="python",
        network_allowlist=(),
        call_timeout_seconds=60,
        max_concurrent_calls=8,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        revision_id=uuid.uuid4(),
        source_hash="a" * 64,
        image_hash="b" * 64,
        tools={"make": ServiceToolSpec("make", {"type": "object", "properties": {}})},
    )
    seen: dict = {}

    async def run(**kwargs):
        seen["result"] = await sd.dispatch_service_tool(
            sd.PreparedServiceCall(info, "make", {}),
            ServiceIdentity(user_id=user.id, email="a@b.c", display_name="A"),
            audit_event_id=None,
            seq_ref=[0],
        )
        return SupervisorResult(response="Report attached.", persona_name="email")

    with (
        patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=run)),
        patch.object(sd.service_secrets, "load_values", AsyncMock(return_value={})),
        patch.object(
            sd.definition_settings,
            "resolve",
            AsyncMock(return_value=sd.definition_settings.Resolved()),
        ),
        patch.object(
            sd,
            "_run_and_settle",
            AsyncMock(return_value=(response, SimpleNamespace(id=uuid.uuid4()))),
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    assert seen["result"]["delivered_files"][0]["name"] == "report.csv"
    refreshed = await _refresh_automation(session_factory, automation.id)
    [(_, monitoring_files)] = await _messages_with_files(session_factory, refreshed.conversation_id)
    assert [(a.filename, a.media_type, a.origin) for a in monitoring_files] == [
        ("report.csv", "text/csv", AttachmentOrigin.SANDBOX_OUTPUT.value)
    ]
    [delivery_id] = (await _fetch_user_conversation_ids(session_factory, user.id)) - {
        refreshed.conversation_id
    }
    [(_, delivery_files)] = await _messages_with_files(session_factory, delivery_id)
    assert [(a.filename, a.byte_size) for a in delivery_files] == [("report.csv", len(CSV))]
