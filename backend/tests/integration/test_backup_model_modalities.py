"""Backup models are held to the attachment modality rule.

A backup engages after the primary model exhausts its retry or fails hard,
and used to receive exactly the primary's input, attachment bytes included —
so a backup that could not read the attachment got it, the provider rejected
the request, and the turn failed with a provider error. Now the backup's
modalities are checked first (``backend.services._model_modalities``, the
rule chat.py's gate applies to the primary):

- the persona's backup, on a tool-less run: a capable backup
  gets the bytes; an incapable one is never called and —
  there is no Supervisor answer to fall back on — the turn is refused
  (``AttachmentsUnreadableError(by_backup=True)``);
- the persona's tool loop (the persona answers its own turns,
  so its loop reads the bytes when its model can): an incapable backup is
  never sent them and the turn ends with ``FallbackCannotReadAttachmentsError``;
  a loop whose model cannot read them stays text-only and its backup is
  unaffected;
- a text-only turn falls back exactly as before.

The Supervisor's own direct-answer/synthesis backups went with those calls.

Drives the real ``Supervisor.run`` / ``PersonaSubagent`` paths with pydantic-ai
``FunctionModel``s that fail or record what they were sent. Only
``resolve_model`` and the MCP tool call are mocked (the MCP call must never
fire), plus the retry backoff's random wait (pinned to zero).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agents.llm import FallbackCannotReadAttachmentsError
from backend.agents.supervisor import AttachmentsUnreadableError, Supervisor
from backend.constants import FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL
from backend.db.constants import AuditStatus, Modality, TraceEventType
from backend.db.models.configuration import Skill
from backend.db.models.providers import LlmModel
from backend.tests.fixtures.persona_access import conversation_selecting, set_persona_backups
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _fetch_audit,
    _fetch_messages,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_failed_turn_persistence import (
    session_factory as _committed_session_factory,
)
from backend.tests.integration.test_tool_less_skills import (
    PNG,
    _binaries_of,
    _drain,
    _events,
    _two_skill_world,
    _World,
)
from backend.tests.integration.test_tool_less_skills import db as _transactional_db

# The two sessions these tests need, shared with the modules they come from:
# a per-test transactional one (the Supervisor paths) and a committed one
# (the chat-turn path, which rolls its own session back on error).
db = _transactional_db
session_factory = _committed_session_factory

BACKUP_ANSWER = "The backup model's answer."
REWRITE_MESSAGE = "rewrite the text in this screenshot warmer"


def _hard_failure(model_name: str) -> ModelHTTPError:
    """A non-transient provider error: the fallback engages at once."""
    return ModelHTTPError(status_code=400, model_name=model_name, body={"error": "bad request"})


def _overloaded(model_name: str) -> ModelHTTPError:
    """A transient provider error: retried once, then the fallback engages."""
    return ModelHTTPError(status_code=503, model_name=model_name, body={"error": "overloaded"})


class _Backup:
    """A backup model: records the attachment bytes of every call it gets
    (non-streamed or streamed) and answers."""

    def __init__(self) -> None:
        self.binaries: list[list[BinaryContent]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.binaries.append(_binaries_of(messages))
        return ModelResponse(parts=[TextPart(content=BACKUP_ANSWER)])

    async def stream(self, messages: list[ModelMessage], info: AgentInfo):
        self.binaries.append(_binaries_of(messages))
        yield BACKUP_ANSWER

    def model(self) -> FunctionModel:
        return FunctionModel(self, stream_function=self.stream)


class _FailingPersonaModel:
    """The persona's primary model: fails hard on every call, recording the
    bytes it was sent (so a test can prove the primary did get them)."""

    def __init__(self) -> None:
        self.binaries: list[list[BinaryContent]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.binaries.append(_binaries_of(messages))
        raise _hard_failure("persona-primary")


async def _model_row(db: AsyncSession, w: _World, name: str, modalities: list[str]) -> LlmModel:
    row = LlmModel(
        provider_id=w.subagent_model.provider_id,
        model_identifier=name,
        display_name=name,
        modalities=modalities,
    )
    db.add(row)
    await db.flush()
    return row


def _no_supervisor(model_id, _db):
    raise AssertionError("the Supervisor's model is never called on these turns")


async def _run(
    db: AsyncSession,
    w: _World,
    *,
    models: dict[uuid.UUID, FunctionModel],
    message: str,
    attachments: list[BinaryContent] | None,
    skill_name: str,
):
    """One real ``Supervisor.run`` turn of the one selected persona invoking
    *skill_name*; *models* maps each llm_models id to the FunctionModel
    ``resolve_model`` returns for it."""
    conversation = await conversation_selecting(db, w.user.id, w.persona.id)
    skill_id = (await db.execute(select(Skill.id).where(Skill.name == skill_name))).scalar_one()

    async def _resolve_model(model_id, _db):
        return models[model_id]

    mcp = AsyncMock(side_effect=AssertionError("no MCP tool call in these turns"))
    audit_event_id = uuid.uuid4()
    patches = [
        patch("backend.agents.supervisor.resolve_model", side_effect=_no_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", mcp),
        patch("backend.agents.llm.random.uniform", return_value=0),
    ]
    for p in patches:
        p.start()
    try:
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message=message,
            db=db,
            conversation_id=conversation.id,
            attachments=attachments,
            skill_id=skill_id,
        )
    finally:
        for p in reversed(patches):
            p.stop()
        await _drain()
    return result, audit_event_id


# ---------------------------------------------------------------------------
# The persona's backup — a tool-less run
# ---------------------------------------------------------------------------


async def _persona_backup_world(
    db: AsyncSession, backup_modalities: list[str], *, primary_reads_images: bool = True
):
    w, _tool_less = await _two_skill_world(db)
    w.subagent_model.modalities = [Modality.IMAGE.value] if primary_reads_images else []
    backup_row = await _model_row(db, w, "persona-backup", backup_modalities)
    await set_persona_backups(db, w.persona.id, [backup_row.id])
    return w, backup_row


@pytest.mark.asyncio
async def test_persona_primary_fails_and_a_capable_backup_gets_the_bytes(db):
    w, backup_row = await _persona_backup_world(db, [Modality.IMAGE.value])
    primary, backup = _FailingPersonaModel(), _Backup()

    result, audit_event_id = await _run(
        db,
        w,
        models={w.subagent_model.id: FunctionModel(primary), backup_row.id: backup.model()},
        message=REWRITE_MESSAGE,
        attachments=[PNG],
        skill_name="warm-rewrite",
    )

    assert [[b.data for b in call] for call in primary.binaries] == [[PNG.data]]
    assert [[b.data for b in call] for call in backup.binaries] == [[PNG.data]]
    assert result.response == BACKUP_ANSWER
    assert result.persona_id == w.persona.id
    fallbacks = [
        e
        for e in await _events(db, audit_event_id)
        if e.event_type == TraceEventType.LLM_FALLBACK.value
    ]
    assert len(fallbacks) == 1


@pytest.mark.asyncio
async def test_persona_primary_fails_and_an_incapable_backup_is_not_called(db):
    """The backup declares no image modality: it is never sent the image,
    and with no Supervisor answer left the turn is refused."""
    w, backup_row = await _persona_backup_world(db, [])
    primary, backup = _FailingPersonaModel(), _Backup()

    with pytest.raises(AttachmentsUnreadableError) as exc_info:
        await _run(
            db,
            w,
            models={w.subagent_model.id: FunctionModel(primary), backup_row.id: backup.model()},
            message=REWRITE_MESSAGE,
            attachments=[PNG],
            skill_name="warm-rewrite",
        )

    assert exc_info.value.by_backup is True
    assert len(primary.binaries) == 1, "the primary was tried"
    assert backup.binaries == [], "the backup cannot read the image and must not be called"


@pytest.mark.asyncio
async def test_persona_text_only_turn_still_falls_back_to_an_incapable_backup(db):
    """No attachment: the backup's modalities do not matter — it is called."""
    w, backup_row = await _persona_backup_world(db, [])
    primary, backup = _FailingPersonaModel(), _Backup()

    result, _ = await _run(
        db,
        w,
        models={w.subagent_model.id: FunctionModel(primary), backup_row.id: backup.model()},
        message="rewrite 'hi there' warmer",
        attachments=None,
        skill_name="warm-rewrite",
    )

    assert backup.binaries == [[]]
    assert result.response == BACKUP_ANSWER


# ---------------------------------------------------------------------------
# The persona's backup — a tool loop (it reads the bytes)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persona_tool_loop_reads_the_bytes_and_an_incapable_backup_is_not_called(db):
    """An image turn invoking a skill WITH tools: the persona answers the
    turn itself, so its tool loop is sent the bytes (its model reads
    images). When it fails, a backup that cannot read them is never called
    — ``FallbackCannotReadAttachmentsError``, never a provider rejection."""
    w, backup_row = await _persona_backup_world(db, [])
    primary, backup = _FailingPersonaModel(), _Backup()

    with pytest.raises(FallbackCannotReadAttachmentsError):
        await _run(
            db,
            w,
            models={w.subagent_model.id: FunctionModel(primary), backup_row.id: backup.model()},
            message="summarise the ledger shown in this screenshot",
            attachments=[PNG],
            skill_name="ledger-summary",
        )

    assert [[b.data for b in call] for call in primary.binaries] == [[PNG.data]]
    assert backup.binaries == []


@pytest.mark.asyncio
async def test_tool_loop_whose_model_cannot_read_stays_text_only_backup_unaffected(db):
    """The loop's model declares no image modality: it is sent the text
    marker only (it reaches the file through `<attachment:N>` tokens), so
    its backup still takes over when it fails — and still gets no bytes."""
    w, backup_row = await _persona_backup_world(db, [], primary_reads_images=False)
    primary, backup = _FailingPersonaModel(), _Backup()

    result, _ = await _run(
        db,
        w,
        models={w.subagent_model.id: FunctionModel(primary), backup_row.id: backup.model()},
        message="summarise the ledger shown in this screenshot",
        attachments=[PNG],
        skill_name="ledger-summary",
    )

    assert primary.binaries == [[]], "the loop's model cannot read the image"
    assert backup.binaries == [[]]
    assert result.response == BACKUP_ANSWER


# ---------------------------------------------------------------------------
# chat.py: the refused fallback ends the turn with a clear message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_turn_ends_with_the_fallback_message_not_a_provider_error(session_factory):
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conversation = await _make_conversation(session_factory, user.id)
    captured: dict = {}

    async def _run_impl(**kwargs):
        captured["audit_event_id"] = kwargs["audit_event_id"]
        raise FallbackCannotReadAttachmentsError("supervisor-primary", "supervisor-backup")

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run_impl)
    ws = FakeWebSocket()
    with (
        patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)),
        patch("backend.api.chat.selection_state", AsyncMock(return_value="live")),
    ):
        async with session_factory() as turn_db:
            await chat_module._process_turn(
                ws, user, turn_db, {"message": "hi", "conversation_id": str(conversation.id)}
            )
    await _drain()

    stored = await _fetch_messages(session_factory, conversation.id)
    assert ws.frames_of_type("error") == [
        {
            "type": "error",
            "code": "fallback_no_attachment_support",
            "detail": FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL,
            # The prompt's turn id: the audit id, since this
            # frame sent no client_turn_id.
            "turn_id": str(captured["audit_event_id"]),
            # The model failed, so a retry can succeed; no write
            # ran; the stored prompt's id rides along.
            "retryable": True,
            "wrote_tools": [],
            "skills_changed": False,
            "user_message_id": str(stored[0].id),
        }
    ]
    audit = await _fetch_audit(session_factory, captured["audit_event_id"])
    assert audit is not None and audit.status == AuditStatus.ERROR
    assert audit.response_summary == FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL
    messages = await _fetch_messages(session_factory, conversation.id)
    assert [m.role for m in messages] == ["user", "assistant"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("document", "by_backup", "code"),
    [
        (False, False, "model_no_image_support"),
        (True, False, "model_no_document_support"),
        (False, True, "fallback_no_attachment_support"),
    ],
)
async def test_chat_turn_unreadable_attachments_end_with_a_clear_code(
    session_factory, document, by_backup, code
):
    """The persona's run cannot read the attachment — chat
    answers with the same codes its pre-persist gate uses."""
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conversation = await _make_conversation(session_factory, user.id)

    async def _run_impl(**kwargs):
        raise AttachmentsUnreadableError("no", document=document, by_backup=by_backup)

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run_impl)
    ws = FakeWebSocket()
    with (
        patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)),
        patch("backend.api.chat.selection_state", AsyncMock(return_value="live")),
    ):
        async with session_factory() as turn_db:
            await chat_module._process_turn(
                ws, user, turn_db, {"message": "hi", "conversation_id": str(conversation.id)}
            )
    await _drain()

    assert [f["code"] for f in ws.frames_of_type("error")] == [code]
