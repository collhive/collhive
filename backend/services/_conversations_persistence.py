"""Conversation create/load/persist helpers — single source of truth for chat-handler I/O.

Private db-taking helper — moved verbatim out of
``backend/conversations/persistence.py``. Every function here takes the
CALLER's already-open ``db`` session and never opens one of its own; this
mirrors ``backend/services/_automations_engine.py``'s established shape, not
because this domain shares the engine's multi-commit transaction-boundary
requirement, but because its real callers already hold a session for other
load-bearing reasons this move must not disturb:

  * ``backend/api/chat.py`` holds ONE session across the whole chat turn
    (sourced from the ``services._session`` seam) and passes it through
    create/load/persist calls that must all land in that turn's Postgres
    transaction — including the failed-turn path, where the turn's
    ``finally`` does ``await db.rollback()`` *before* persisting the
    assistant error message on the SAME session (a fix for turns that
    aborted the transaction: without the rollback-then-persist ordering,
    persisting the error message on an already-failed transaction raised
    ``InFailedSQLTransactionError`` instead, leaving no assistant row at
    all — a blank turn on reload). A function here that opened its own
    session would silently be a DIFFERENT connection, invisible to that
    rollback.
  * ``backend/automations/runner.py`` (engine) passes the run's own
    session, for the same reason ``_automations_engine.py`` exists — a run
    commits several times under one logical unit of work.

Also carries ``reap_expired_conversations`` (moved from
``backend/conversations/reaper.py``): the retention reaper's
loop (``backend/conversations/reaper.py::run_conversation_reaper_loop``) owns
a per-tick session via the same seam and calls it exactly the way it always
called the function that used to live in that module — one session, one
DELETE, one commit, unchanged.

Do NOT add a function here that opens its own session — see
``_automations_engine.py``'s docstring for why that would silently change
which connection/transaction a caller's queries run on.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Text, delete, func, literal, or_, select, update
from sqlalchemy import not_ as sa_not
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agents._history import (
    LoadedHistory,
    estimate_tokens,
    fit_history,
    ratio_from_calls,
    summary_block,
)
from backend.agents.resume import ResumeState, ResumeStateError
from backend.constants import (
    DEFAULT_HISTORY_MAX_TOKENS,
    HISTORY_LOAD_CHUNK,
    HISTORY_SKIPPED_REPORT_MAX,
)
from backend.conversations.attachments import is_sandbox_only_media_type
from backend.db.constants import (
    AttachmentOrigin,
    AuditStatus,
    CopiedAnswerStatus,
    CutOffReason,
    EnvironmentSessionEndReason,
    StorageBackend,
    TraceEventType,
    TurnStatus,
)
from backend.db.models.conversations import (
    Conversation,
    ConversationDraft,
    ConversationPersona,
    Message,
    MessageAttachment,
)
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.tenant import TenantConfig
from backend.services import environment_sessions, message_secrets
from backend.services._conversations_crypto import (
    decrypt_attachment_data,
    decrypt_message_content,
    derive_user_dek,
    encrypt_message_content,
    try_decrypt_message_content,
)
from backend.services.conversation_summary import load_rolling_summary
from backend.services.save_as_suggestion import encrypt_save_as
from backend.services.turn_queue import (
    live_clause,
    requeue_dead_turns_in,
    user_scope,
    waiting_clause,
)
from backend.services.user_choices import encrypt_user_choices
from backend.storage import (
    build_object_key,
    get_blob_store_for_backend,
    resolve_blob_store,
)

logger = logging.getLogger(__name__)


# Bind-parameter safety margin for the chunked SELECT below — asyncpg caps a single statement at
# 32767 bind parameters, one
# per id when unchunked via `.in_(...)`. 1000 is comfortably under that cap
# with a wide margin, and small enough that even a pathological single
# chunk failure (see `collect_attachment_blob_refs`'s own per-chunk
# try/except) never loses more than 1000 conversations' worth of refs.
# Module-level (not a magic literal inline) so a test can monkeypatch it
# down to exercise the multi-chunk path without materializing thousands of
# real rows.
_ATTACHMENT_BLOB_REF_CHUNK_SIZE = 1000

# One (storage_backend, object_key) pair identifying where one attachment's
# bytes live — collected while the row still exists, consumed after the
# row is gone.
AttachmentBlobRef = tuple[str, str | None]


def _chunked(items: list[UUID], size: int) -> list[list[UUID]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


async def collect_attachment_blob_refs(
    db: AsyncSession, conversation_ids: list[UUID]
) -> list[AttachmentBlobRef]:
    """Read every attachment's ``(storage_backend, object_key)`` under the
    given conversations — call this BEFORE the caller's own cascade/DELETE
    removes the ``message_attachments`` rows, then pass what it returns to
    :func:`delete_attachment_blobs` AFTER that delete has committed (reordered — see that
    function's own docstring for why the blob delete itself must come
    strictly after the row delete's commit, not before).

    **Never raises**: the query is chunked at
    ``_ATTACHMENT_BLOB_REF_CHUNK_SIZE`` conversation ids per ``SELECT`` —
    unchunked, a single install with tens of thousands of expiring
    conversations in one reaper tick blew straight through asyncpg's
    ~32767-bind-parameter cap, raised `InterfaceError`, and — because that
    raise happened BEFORE the actual retention `DELETE`, not after — left
    retention permanently stuck (the same oversized set recurs every
    tick). Each chunk is ALSO individually wrapped: a failure on one chunk
    (a transient DB error, not just an oversized statement) is logged at
    WARNING and skipped rather than aborting the whole collection, so a
    partial result (fewer attachments cleaned up, never zero conversations
    actually deleted) is always what a caller gets back — this function
    treats "collect nothing" as an acceptable outcome and "block the
    caller's real delete" as never acceptable.
    """
    if not conversation_ids:
        return []
    refs: list[AttachmentBlobRef] = []
    for chunk in _chunked(list(conversation_ids), _ATTACHMENT_BLOB_REF_CHUNK_SIZE):
        try:
            rows = (
                await db.execute(
                    select(MessageAttachment.storage_backend, MessageAttachment.object_key)
                    .join(Message, Message.id == MessageAttachment.message_id)
                    .where(Message.conversation_id.in_(chunk))
                )
            ).all()
            refs.extend((storage_backend, object_key) for storage_backend, object_key in rows)
            # Pending uploads bound to the conversation (no message): they
            # cascade with it too.
            pending = (
                await db.execute(
                    select(MessageAttachment.storage_backend, MessageAttachment.object_key).where(
                        MessageAttachment.message_id.is_(None),
                        MessageAttachment.conversation_id.in_(chunk),
                    )
                )
            ).all()
            refs.extend((storage_backend, object_key) for storage_backend, object_key in pending)
        except Exception:
            logger.warning(
                "Attachment blob ref collection failed for a chunk of %d conversation(s) — "
                "the caller's own row delete proceeds regardless; any attachments in this "
                "chunk are left for a future reconciliation sweep.",
                len(chunk),
                exc_info=True,
            )
    return refs


def delete_attachment_blobs(refs: list[AttachmentBlobRef]) -> None:
    """Best-effort ``BlobStore.delete`` for every ``(storage_backend,
    object_key)`` ref already collected by :func:`collect_attachment_blob_refs`.

    **Call this AFTER the caller's row delete has committed**, never before: deleting the blob
    first and the row
    delete second means a commit failure (an FK RESTRICT, a serialization
    failure, a dropped connection) leaves a row whose bytes are already
    gone — a permanently UNREADABLE attachment, not a merely orphaned
    object. Deleting the row first and the blob second, the ordering here,
    has only the opposite failure mode — a stray external object outliving
    a row that's already gone — and that failure mode already has an owner
    (a reconciliation sweep). This function takes NO
    session and does NO database I/O of its own on purpose: every DB read
    it might need already happened in ``collect_attachment_blob_refs``,
    before the row delete — by the time this runs, the rows this ``refs``
    list describes no longer exist to be re-read.

    Every ref resolves its OWN backend (dual-read/dual-delete, same rule as
    the read path in ``backend.services.conversations``) — never the
    process-wide ``BLOB_STORE`` setting. **Never raises**: every failure
    (an unknown/unimplemented backend, a store outage) is caught and
    tallied; if any failed, ONE summary WARNING is logged (with the count
    and the first failure's traceback), not one full traceback per
    attachment — a backend outage during a large reap would otherwise
    write one stack trace per row.

    **Deliberately a plain (non-``async``) function that does real blocking
    I/O**: for a ``postgres`` ref
    this is a no-op, but for ``filesystem`` it's a real, synchronous
    ``os.unlink`` per attachment. Every caller (below) MUST run it via
    ``await asyncio.to_thread(delete_attachment_blobs, refs)``, never call
    it directly from a coroutine — a bulk reap sweeping many stale
    conversations would otherwise block the whole event loop, one
    ``unlink`` at a time, for as long as the sweep takes.
    """
    failures = 0
    first_exc: BaseException | None = None
    for storage_backend, object_key in refs:
        try:
            store = get_blob_store_for_backend(StorageBackend(storage_backend))
            store.delete(object_key or "")
        except Exception as exc:  # noqa: BLE001 - must never propagate, see docstring
            failures += 1
            if first_exc is None:
                first_exc = exc
    if failures:
        logger.warning(
            "Attachment blob delete failed for %d attachment(s) out of %d — the row "
            "delete already committed; each failure leaves a stray object for a future "
            "reconciliation sweep. First failure below.",
            failures,
            len(refs),
            exc_info=first_exc,
        )


async def create_conversation(
    db: AsyncSession, user_id: UUID, *, title: str | None = None
) -> Conversation:
    """Create a new conversation.

    ``title`` (optional) sets the title explicitly at creation time (encrypted
    under the owner's DEK, like any other conversation content). Used by the
    automation runner so an automation's conversation is titled with the
    automation's display name — deterministic, no LLM call, and it prevents
    ``conversation.message_count == 2`` from firing the auto-title-generation
    path once the run's prompt + result messages are persisted.
    """
    conv = Conversation(user_id=user_id)
    if title is not None:
        conv.title = await encrypt_message_content(db, title, user_id)
    db.add(conv)
    await db.commit()
    await db.refresh(conv)
    return conv


async def load_conversation_owned_by(
    db: AsyncSession, conversation_id: UUID, user_id: UUID
) -> Conversation | None:
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user_id:
        return None
    return conv


async def _history_cap_tokens(db: AsyncSession) -> int:
    """``system_config.history_max_tokens``: read per prompt, so
    an admin's change applies to the next one."""
    value = (
        await db.execute(select(SystemConfig.history_max_tokens).limit(1))
    ).scalar_one_or_none()
    return value if isinstance(value, int) and value > 0 else DEFAULT_HISTORY_MAX_TOKENS


async def measured_chars_per_token(db: AsyncSession, conversation_id: UUID) -> tuple[float, bool]:
    """``(ratio, measured)``: characters per token measured on the
    conversation's previous prompt - the audit row the LAST ASSISTANT MESSAGE
    points to (``messages.audit_event_id``, a primary-key lookup), so a newer
    row of the conversation that no answer owns (an automation's, a concurrent
    turn's) is never read. ``ratio_from_calls`` says which of its calls count.
    ``(CHARS_PER_TOKEN, False)`` when there is no such answer or row, or nothing
    usable in it."""
    answered = (
        select(Message.audit_event_id)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.audit_event_id.is_not(None),
        )
        .order_by(Message.sequence.desc())
        .limit(1)
        .scalar_subquery()
    )
    usage = (
        await db.execute(select(AuditEvent.token_usage).where(AuditEvent.id == answered))
    ).scalar_one_or_none()
    calls = usage.get("calls") if isinstance(usage, dict) else None
    return ratio_from_calls(calls)


async def _read_history_chunk(
    db: AsyncSession, page: list, dek: str, user_id: UUID
) -> tuple[list[tuple[str, int, str]], int | None, int, list[tuple[UUID, int]]]:
    """One chunk of the history walk: ``(readable rows as (role,
    sequence, content), newest-first; the sequence of the chunk's last row,
    readable or not; how many rows the chunk held; the unreadable ones as
    (message id, sequence))``.

    The fast path decrypts the whole chunk in SQL, one round trip, under a
    savepoint. Only when that raises (one damaged row fails the statement) does
    it read the chunk's ciphertext and decrypt each row under its own savepoint,
    skipping the ones that fail - so the common case costs what it always did,
    and a damaged chunk costs one failed statement, one read and one
    short statement per row."""
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(
                        Message.role,
                        Message.sequence,
                        func.pgp_sym_decrypt(Message.content, literal(dek, Text)).label("content"),
                    )
                    .where(*page)
                    .order_by(Message.sequence.desc())
                    .limit(HISTORY_LOAD_CHUNK)
                )
            ).all()
        readable = [(m.role, int(m.sequence), m.content) for m in rows]
        return readable, (rows[-1].sequence if rows else None), len(rows), []
    except Exception:  # noqa: BLE001 - any row may be the damaged one; found below
        logger.debug("History chunk failed to decrypt as a whole; reading it row by row")
    raw = (
        await db.execute(
            select(Message.id, Message.role, Message.sequence, Message.content)
            .where(*page)
            .order_by(Message.sequence.desc())
            .limit(HISTORY_LOAD_CHUNK)
        )
    ).all()
    readable = []
    skipped: list[tuple[UUID, int]] = []
    for m in raw:
        try:
            # A savepoint: a failed decrypt aborts only its own statement.
            async with db.begin_nested():
                content = await decrypt_message_content(db, m.content, user_id)
        except Exception:  # noqa: BLE001 - unreadable row: skipped, never fatal
            skipped.append((m.id, int(m.sequence)))
            continue
        readable.append((m.role, int(m.sequence), content))
    return readable, (raw[-1].sequence if raw else None), len(raw), skipped


async def load_history_for_llm(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
    *,
    before_sequence: int | None = None,
) -> LoadedHistory:
    """The CANDIDATE history of a turn: decrypted
    [{role, content}] to pass as ``message_history``, oldest first, as a
    ``LoadedHistory`` that also carries the chars-per-token ratio it was
    sized with.

    Messages are read newest first until their estimated size reaches
    ``system_config.history_max_tokens`` - the cost cap, the most any model
    call may carry (the newest message is kept even if it alone exceeds it).
    Each call then fits what its own model's window leaves room for
    (``backend.agents._history.HistoryFit``). The estimate is characters over
    a ratio: ``CHARS_PER_TOKEN``, or the one measured on the conversation's
    previous prompt (``measured_chars_per_token``).

    Automation conversations: the candidate stops at the **most recent run
    boundary** — the first message of the latest automation run — inclusive,
    and is never earlier. This is the load-bearing rule: a
    scheduled run itself passes no history at all (the caller simply never
    calls this function for that path), but once the owner types a follow-up
    into that conversation, they should continue with *that run's* context
    only, not have earlier runs bleed in. The divider the frontend draws at
    each ``automation_run_id`` change is the visible edge of this same
    boundary.

    ``before_sequence`` (a ``retry_of`` turn): only messages
    strictly before that sequence — the retried user message's own. That
    message is the turn's prompt, given once as the model input, and
    everything after it is a failed attempt's error reply; neither belongs
    in the history.
    """
    cap = await _history_cap_tokens(db)
    ratio, measured = await measured_chars_per_token(db, conversation_id)
    dek = derive_user_dek(user_id)
    boundary_seq = await _latest_run_boundary_sequence(db, conversation_id)
    conditions = [Message.conversation_id == conversation_id]
    if before_sequence is not None:
        conditions.append(Message.sequence < before_sequence)
    if boundary_seq is not None:
        conditions.append(Message.sequence >= boundary_seq)

    newest_first: list[dict] = []
    sequences_newest_first: list[int] = []
    skipped: list[tuple[UUID, int]] = []
    chars = 0
    last_sequence: int | None = None
    while True:
        page = [*conditions]
        if last_sequence is not None:
            page.append(Message.sequence < last_sequence)
        chunk, last_in_chunk, chunk_rows, chunk_skipped = await _read_history_chunk(
            db, page, dek, user_id
        )
        if chunk_rows == 0:
            break
        skipped.extend(chunk_skipped)
        for role, sequence, content in chunk:
            if role == "assistant" and not content.strip():
                # The empty reply that closes a chained step (``chain_step`` set, no text):
                # a blank assistant block is refused by some providers (Bedrock, Google).
                continue
            newest_first.append({"role": role, "content": content})
            sequences_newest_first.append(sequence)
            chars += len(content)
        last_sequence = last_in_chunk
        if estimate_tokens(chars, ratio) > cap or chunk_rows < HISTORY_LOAD_CHUNK:
            break
    if skipped:
        shown = skipped[:HISTORY_SKIPPED_REPORT_MAX]
        logger.warning(
            "Skipped %d undecryptable message(s) loading the history of conversation %s: "
            "message ids %s, sequences %s%s",
            len(skipped),
            conversation_id,
            [str(i) for i, _ in shown],
            [n for _, n in shown],
            f" (and {len(skipped) - len(shown)} more)" if len(skipped) > len(shown) else "",
        )
    # The rolling summary counts as history in the cost cap, so a
    # growing summary never squeezes out recent messages.
    summary = await load_rolling_summary(
        db, conversation_id, user_id, boundary_sequence=boundary_seq
    )
    summary_chars = len(summary_block(summary.text)) if summary.enabled and summary.text else 0
    ordered = list(reversed(newest_first))
    ordered_sequences = list(reversed(sequences_newest_first))
    kept = fit_history(
        ordered,
        fixed_chars=summary_chars,
        window=cap,
        reserve=0,
        ratio=ratio,
    )
    history = LoadedHistory(kept, ordered_sequences[len(ordered) - len(kept) :])
    history.chars_per_token = ratio
    history.ratio_measured = measured
    history.skipped_unreadable = sorted(n for _, n in skipped)
    if summary.enabled:
        history.summary = summary
        # The newest stored message older than the candidate's first: the cost
        # cap left it (and anything before it) out, so a summary must cover it.
        if history.sequences:
            history.older_max_sequence = (
                await db.execute(
                    select(func.max(Message.sequence)).where(
                        *conditions, Message.sequence < history.sequences[0]
                    )
                )
            ).scalar_one_or_none()
    return history


class RetryNotAllowed(Exception):
    """A ``retry_of`` names no message this turn may re-run."""


class AttachmentUnreadable(Exception):
    """A stored attachment can no longer be read (a missing blob file, or a
    failed decrypt)."""


async def read_message_files(
    db: AsyncSession,
    msg: Message,
    user_id: UUID,
    *,
    skip_sandbox_only: bool = False,
) -> list[tuple[bytes, str, str | None]]:
    """The stored attachments of user message *msg* as ``(plaintext bytes,
     media_type, filename)``, in upload order (``created_at``, ``id``) — read
     back by reference, shared by ``load_retry_target`` and a Continue.
    *skip_sandbox_only* leaves out the types no model reads.
    Raises ``AttachmentUnreadable`` when one cannot be
     read."""
    att_rows = (
        (
            await db.execute(
                select(MessageAttachment)
                .where(MessageAttachment.message_id == msg.id)
                .order_by(MessageAttachment.created_at, MessageAttachment.id)
            )
        )
        .scalars()
        .all()
    )
    files: list[tuple[bytes, str, str | None]] = []
    for att in att_rows:
        if skip_sandbox_only and is_sandbox_only_media_type(att.media_type):
            continue
        try:
            # A savepoint: a failed pgcrypto decrypt aborts the statement,
            # and the turn's session must stay usable for the refusal.
            async with db.begin_nested():
                raw = await read_attachment_plaintext(db, att, user_id)
        except Exception as exc:  # a missing blob file, or a failed decrypt
            logger.warning(
                "Attachment %s of message %s can no longer be read",
                att.id,
                msg.id,
                exc_info=True,
            )
            raise AttachmentUnreadable(str(att.id)) from exc
        files.append((raw, att.media_type, att.filename))
    return files


async def _read_prompt_text(db: AsyncSession, msg: Message, user_id: UUID) -> str:
    """The stored prompt's text, or ``RetryNotAllowed`` when it cannot be
    decrypted: the caller turns that into its clean refusal instead
    of a raw database error. Logs ids only."""
    text_plain = await try_decrypt_message_content(db, msg.content, user_id)
    if text_plain is None:
        logger.warning(
            "The prompt %s of conversation %s can no longer be read",
            msg.id,
            msg.conversation_id,
        )
        raise RetryNotAllowed("the original message can't be read")
    return text_plain


async def load_retry_target(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, message_id: UUID
) -> tuple[Message, str, list[tuple[bytes, str, str | None]], UUID]:
    """``_load_prompt_target`` for a ↻ Retry (see it for the rule); the
    prompt row, its text, its files and the claim's token."""
    msg, text_plain, files, claim, _state = await _load_prompt_target(
        db, conversation_id, user_id, message_id, resume=False
    )
    return msg, text_plain, files, claim


async def load_resume_target(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, message_id: UUID
) -> tuple[Message, str, list[tuple[bytes, str, str | None]], UUID, ResumeState]:
    """The prompt a ``resume_of`` turn continues: everything
    ``load_retry_target`` returns, plus the failed attempt's stored tool calls
    (``ResumeState``). Refused (``RetryNotAllowed``) on every ground ↻ Retry
    is, and also when the latest attempt left no stored set (it made no tool
    call, failed with a code no second try fixes, or its set was cleared) or
    the stored set cannot be read. Claims the prompt like a retry."""
    msg, text_plain, files, claim, state = await _load_prompt_target(
        db, conversation_id, user_id, message_id, resume=True
    )
    assert state is not None
    return msg, text_plain, files, claim, state


async def _load_prompt_target(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
    message_id: UUID,
    *,
    resume: bool,
) -> tuple[Message, str, list[tuple[bytes, str, str | None]], UUID, ResumeState | None]:
    """The stored user message a ``retry_of`` turn re-runs: the row, its decrypted text, and its
    stored
    attachments as ``(plaintext bytes, media_type, filename)`` — read back
    by reference, never re-uploaded or stored a second time.

    Raises ``RetryNotAllowed`` unless *message_id* is a ``user`` message of
    *conversation_id*, a conversation *user_id* owns, and ``retry_eligibility``
    allows it — the latest user message, still unanswered, not refused for
    access, and no longer possibly running (see that function; the listing
    applies the same rule). Also raised
    when one of its attachments can no longer be read (a missing blob
    file): re-running the prompt without it is the dropped-file bug this
    path exists to fix. And raised when another attempt claimed the prompt
    first (``claim_turn``): a returned prompt carries this
    attempt's first heartbeat, committed; the claim's token comes back
    last in the tuple.

    The attachments come back in ``(created_at, id)`` order, which is the
    upload order: ``persist_message_attachments`` gives each row of one
    message a strictly increasing ``created_at`` (one transaction's
    ``now()`` would make them all equal, and the order random). The retried
    run numbers its ``<attachment:N>`` markers from this list, as the first
    attempt did.
    """
    msg = (
        await db.execute(
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == message_id,
                Message.conversation_id == conversation_id,
                Conversation.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if msg is None or msg.role != "user":
        raise RetryNotAllowed("not a user message of this conversation")
    # The one rule, shared with the listing (`MessageOut.retry`).
    eligibility = await retry_eligibility(db, conversation_id, msg)
    if not eligibility.allowed:
        raise RetryNotAllowed(eligibility.reason or "not retryable")
    state: ResumeState | None = None
    if resume:
        if not eligibility.can_resume:
            raise RetryNotAllowed("the latest attempt kept no tool calls to continue from")
        state = await _read_resume_state(db, conversation_id, msg, user_id)
        if state.pause is not None:
            # A Continue is not the answer to a pause
            # (an abandoned resumed attempt may still hold the paused
            # checkpoint): the pause record is dropped.
            state = replace(state, pause=None)

    text_plain = await _read_prompt_text(db, msg, user_id)
    try:
        files = await read_message_files(db, msg, user_id)
    except AttachmentUnreadable as exc:
        raise RetryNotAllowed("an attachment can no longer be read") from exc
    # The claim, last (a refusal above leaves no fresh stamp
    # behind) and committed at once — two ↻ Retry frames that both passed
    # the check above cannot both start the prompt. From here the caller
    # owns the attempt and must end it on every exit (`end_turn_attempt`).
    claim = await claim_turn(db, msg)
    if claim is None:
        raise RetryNotAllowed("the prompt may still be running")
    await db.commit()
    return msg, text_plain, files, claim, state


class PausedTargetMismatch(RetryNotAllowed):
    """The named prompt is not a user message of this user's conversation: not
    a paused turn to end or fail."""


async def load_paused_resume_target(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, message_id: UUID, claim: UUID
) -> tuple[Message, str, list[tuple[bytes, str, str | None]], UUID, ResumeState]:
    """The prompt a PAUSED turn's new attempt continues:
    everything ``load_resume_target`` returns, for a prompt the answer (or the
    desktop) has already claimed - it is ``queued`` under *claim*, which the
    caller took atomically in ``backend.services.paused_turns``. So there is no
    eligibility check and no new claim here: the prompt is read back with its
    checkpoint. Refused (``RetryNotAllowed``) when the row is not that claimed
    prompt (another attempt took it since), or its checkpoint or attachments
    cannot be read."""
    msg = (
        await db.execute(
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == message_id,
                Message.conversation_id == conversation_id,
                Conversation.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if msg is None or msg.role != "user":
        raise PausedTargetMismatch("not a user message of this conversation")
    held = (
        await db.execute(
            select(Message.heartbeat_claim, Message.turn_status, Message.heartbeat_ended).where(
                Message.id == message_id
            )
        )
    ).one()
    if held.heartbeat_claim != claim or held.heartbeat_ended:
        raise RetryNotAllowed("the paused turn was taken by another attempt")
    state = await _read_resume_state(db, conversation_id, msg, user_id)
    text_plain = await _read_prompt_text(db, msg, user_id)
    try:
        files = await read_message_files(db, msg, user_id)
    except AttachmentUnreadable as exc:
        raise RetryNotAllowed("an attachment can no longer be read") from exc
    return msg, text_plain, files, claim, state


async def load_queued_target(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
    message_id: UUID,
    claim: UUID,
    *,
    kind: str,
    continued: bool,
) -> tuple[Message, str, list[tuple[bytes, str, str | None]], UUID, ResumeState | None]:
    """The prompt a runner claimed from the queue: what
    ``load_retry_target``/``load_paused_resume_target`` return, for an attempt
    already claimed (``queued`` under *claim*, then taken by this runner) - so no
    eligibility check and no new claim here. Its text and files are read back by
    reference, like a Retry's.

    The checkpoint (the gathered tool calls; ``None``: a fresh start): required
    for a resumed attempt (*kind* ``resume`` | ``paused``); read for an attempt
    put back on the queue after its runner died or stopped (*continued*), when it
    has one; and never read for a plain prompt or a Retry, whatever an earlier
    attempt left on the row.

    Refused (``RetryNotAllowed``) when the row is not the prompt of this user's
    conversation or *claim* no longer holds it (another attempt took it), or its
    checkpoint or a file cannot be read."""
    msg = (
        await db.execute(
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == message_id,
                Message.conversation_id == conversation_id,
                Conversation.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if msg is None or msg.role != "user":
        raise PausedTargetMismatch("not a user message of this conversation")
    held = (
        await db.execute(
            select(Message.heartbeat_claim, Message.heartbeat_ended, Message.turn_checkpoint).where(
                Message.id == message_id
            )
        )
    ).one()
    if held.heartbeat_claim != claim or held.heartbeat_ended:
        raise RetryNotAllowed("the queued turn was taken by another attempt")
    state: ResumeState | None = None
    if kind in ("resume", "paused"):
        state = await _read_resume_state(db, conversation_id, msg, user_id)
        if kind == "resume" and state.pause is not None:
            # A Continue is not the answer to a pause: the record is dropped.
            state = replace(state, pause=None)
    elif continued and held.turn_checkpoint is not None:
        state = await _read_resume_state(db, conversation_id, msg, user_id)
    text_plain = await _read_prompt_text(db, msg, user_id)
    try:
        files = await read_message_files(db, msg, user_id)
    except AttachmentUnreadable as exc:
        raise RetryNotAllowed("an attachment can no longer be read") from exc
    return msg, text_plain, files, claim, state


async def _latest_reply_of(
    db: AsyncSession, conversation_id: UUID, prompt: Message
) -> Message | None:
    """The newest assistant message after *prompt* (its latest attempt's
    reply, if it stored one)."""
    return (
        await db.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.sequence > prompt.sequence,
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _read_resume_state(
    db: AsyncSession, conversation_id: UUID, prompt: Message, user_id: UUID
) -> ResumeState:
    """The decrypted, parsed set to continue *prompt* from. Raises
    ``RetryNotAllowed`` when there is none or it cannot be read.

    a per-call checkpoint on the prompt itself (``turn_checkpoint``,
    left by an attempt that died - the end of an attempt clears it) is the
    newest set and wins; otherwise the set stored on the prompt's latest
    reply (``resume_state``)."""
    checkpoint = (
        await db.execute(select(Message.turn_checkpoint).where(Message.id == prompt.id))
    ).scalar_one_or_none()
    stored: bytes | None = checkpoint
    holder = prompt.id
    if stored is None:
        reply = await _latest_reply_of(db, conversation_id, prompt)
        if reply is None or reply.resume_state is None:
            raise RetryNotAllowed("no stored tool calls")
        stored, holder = reply.resume_state, reply.id
    try:
        # A savepoint: a failed pgcrypto decrypt aborts the statement, and the
        # turn's session must stay usable for the refusal.
        async with db.begin_nested():
            text = await decrypt_message_content(db, stored, user_id)
        return ResumeState.loads(text)
    except ResumeStateError as exc:
        raise RetryNotAllowed("the stored tool calls are unreadable") from exc
    except Exception as exc:
        logger.warning("Resume state of message %s can no longer be read", holder, exc_info=True)
        raise RetryNotAllowed("the stored tool calls are unreadable") from exc


async def clear_resume_state(db: AsyncSession, conversation_id: UUID, prompt_sequence: int) -> None:
    """Drop every stored resume set after the prompt at *prompt_sequence*
    its prompt has been answered, so the failed attempts' calls
     are no longer needed (and no longer held). Committed with the caller's
     next write."""
    await db.execute(
        update(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.sequence > prompt_sequence,
            Message.resume_state.is_not(None),
        )
        .values(resume_state=None)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


@dataclass(frozen=True)
class RetryEligibility:
    """Whether a ``retry_of`` naming a conversation's latest user message
     would be accepted now, and the writes its earlier attempts dispatched.
    Built by ``retry_eligibility`` — the ONE rule both the
     enforcement (``load_retry_target``) and the listing
     (``MessageOut.retry``) use, so they cannot drift."""

    allowed: bool
    # Why not, when not allowed (server-side logs and tests only).
    reason: str | None
    # The prompt may still be running on another connection: no outcome is
    # recorded yet and `turn_may_be_running` says so (a fresh heartbeat, or
    # — a prompt with none — younger than `CHAT_TURN_MAX_RUNNING_SECONDS`).
    may_be_running: bool
    # `"<tool> (<server display name>)"` for every explicitly mutating tool
    # the prompt's attempts dispatched, once per (server, tool); None when
    # that cannot be determined from the audit trail.
    wrote_tools: list[str] | None
    # The `/` skill the latest attempt invoked (a retry re-sends it), from
    # its audit trail; None when it invoked none (or nothing was recorded).
    skill_id: UUID | None = None
    # For a prompt with no recorded outcome (no reply, no audit
    # row — still running, or stopped by a crash), how long ago its turn's
    # heartbeat was last stamped, in ms, on the database's clock. None
    # otherwise, and for a prompt with no heartbeat (stored).
    heartbeat_age_ms: int | None = None
    # Continue is offered next to ↻ Retry — the latest attempt's
    # error reply holds its stored tool calls (a retryable failure after at
    # least one call). Only meaningful when ``allowed``.
    can_resume: bool = False
    # The code the latest attempt ended with (its recorded
    # ``turn_error``), e.g. ``stopped`` - so a reloaded client can tell a turn
    # the user stopped from a failure without matching text. None when the
    # attempt recorded none.
    last_error_code: str | None = None


@dataclass(frozen=True)
class TurnLiveness:
    """Whether a prompt's latest attempt may still be running."""

    # `turn_may_be_running`'s verdict.
    running: bool
    # How long ago the attempt's heartbeat was last stamped, in ms, measured
    # on the database's clock — while that attempt has not ended (still
    # running, or its process died). None once it ended, and for a prompt
    # with no heartbeat (stored).
    heartbeat_age_ms: int | None


def turn_may_be_running(
    heartbeat_age: timedelta | None,
    prompt_age: timedelta,
    *,
    ended: bool,
    has_outcome: bool,
) -> bool:
    """THE freshness rule, shared by the ↻ Retry decision, the
    retry claim (``claim_turn``, in SQL) and the conversation read's
    ``running``:

    - with a heartbeat: the attempt holding the claim is running iff it has
      not ended (``end_turn_attempt`` — every exit of a claimed attempt
      writes it) and its heartbeat is younger than
      ``CHAT_TURN_HEARTBEAT_STALE_SECONDS`` (a process that died writes no
      end; its stamp goes stale). Recorded outcomes never enter it, so a
      fire-and-forget audit row landing late cannot end a live attempt;
    - with no heartbeat (a prompt stored): the earlier rule —
      running iff nothing was recorded for it and it is no older than
      ``CHAT_TURN_MAX_RUNNING_SECONDS``.
    """
    from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS, CHAT_TURN_MAX_RUNNING_SECONDS

    if heartbeat_age is None:
        return not has_outcome and prompt_age <= timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS)
    return not ended and heartbeat_age < timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS)


async def turn_liveness(db: AsyncSession, message: Message, *, has_outcome: bool) -> TurnLiveness:
    """Read *message*'s heartbeat fresh and judge it by
    ``turn_may_be_running`` (*has_outcome*: a reply or an audit row was
    recorded for it — read only for a prompt with no heartbeat).

    Both ages are the database's (``clock_timestamp()`` minus the stamp),
    never this process's clock or a cached ORM row: the beat is written by
    whichever process runs the turn and read here fresh — so replicas agree
    whatever their clocks."""
    heartbeat_age, prompt_age, ended, waiting = (
        await db.execute(
            select(
                func.clock_timestamp() - Message.heartbeat_at,
                func.clock_timestamp() - Message.created_at,
                Message.heartbeat_ended,
                waiting_clause(),
            ).where(Message.id == message.id)
        )
    ).one()
    if waiting:
        # An attempt waiting in the runner queue is
        # running as far as Retry is concerned, however long it has waited
        # (nothing beats a queued attempt until a runner takes it).
        return TurnLiveness(running=True, heartbeat_age_ms=None)
    return TurnLiveness(
        running=turn_may_be_running(
            heartbeat_age, prompt_age, ended=ended, has_outcome=has_outcome
        ),
        heartbeat_age_ms=(
            None
            if heartbeat_age is None or ended
            else max(0, int(heartbeat_age / timedelta(milliseconds=1)))
        ),
    )


async def claim_turn(db: AsyncSession, message: Message) -> UUID | None:
    """Atomically claim *message* for a new attempt: stamp its
    heartbeat now and clear ``heartbeat_ended``, unless an attempt of it is
    running — its heartbeat fresh and not ended. Returns the claim's fresh
    token (``heartbeat_claim``: every beat and the end write of this
    attempt are guarded by it), or None when not claimed. Not committed:
    the caller commits at once, so a concurrent claim waiting on the row
    lock re-checks against this stamp and loses.

    The same rule as ``turn_may_be_running``, as one guarded UPDATE, so two
    ↻ Retry frames for one prompt — two tabs, two devices, two replicas —
    can never both start it. A prompt with no heartbeat is claimable here:
    its 30-minute rule is ``retry_eligibility``'s, checked before. Whoever
    claims must end the attempt on every exit (``end_turn_attempt``)."""
    from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS

    token = uuid4()
    claimed = (
        await db.execute(
            update(Message)
            .where(
                Message.id == message.id,
                # A PAUSED turn is never claimed by a
                # Retry - it is answered, resumed or stopped, nothing else.
                Message.turn_status.is_distinct_from(TurnStatus.PAUSED.value),
                # Nor one waiting in the runner queue.
                sa_not(waiting_clause()),
                or_(
                    Message.heartbeat_at.is_(None),
                    Message.heartbeat_ended.is_(True),
                    Message.heartbeat_at
                    < func.clock_timestamp() - timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS),
                ),
            )
            .values(
                heartbeat_at=func.clock_timestamp(),
                heartbeat_ended=False,
                heartbeat_claim=token,
                # A new attempt starts queued, like a new prompt.
                turn_status=TurnStatus.QUEUED.value,
                turn_wait_reason=None,
                # The new attempt binds its own frame id.
                turn_frame_id=None,
                # queued by `enqueue_attempt` once its request is stored.
                turn_request=None,
                turn_queued_at=None,
                turn_runner_id=None,
                turn_requeues=0,
                # A new attempt starts from nothing. An older
                # attempt's checkpoint (a crash's, a stop's) must never be replayed
                # by a Retry put back on the queue; a Continue stores its own
                # (the loaded state) right after this claim.
                turn_checkpoint=None,
            )
            .returning(Message.heartbeat_claim)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if claimed is not None:
        # A new attempt of the prompt - its end is new, so
        # an earlier "seen" (of a reply-less end, the prompt itself) no longer
        # covers it.
        await db.execute(
            update(Conversation)
            .where(Conversation.id == message.conversation_id)
            .values(last_seen_message_id=None)
            .execution_options(synchronize_session=False)
        )
    return claimed


async def latest_attempt_restarted_daemons(
    db: AsyncSession, conversation_id: UUID, message: Message
) -> bool:
    """Whether the prompt's latest attempt was stopped by the employee while a call ran in a
    sandbox with background processes (the runner restarted them): its ``turn_stopped`` trace
    row says so. False for any other outcome, and once a later attempt ended otherwise."""
    latest = (
        await db.execute(
            select(AuditEvent.id)
            .where(
                AuditEvent.conversation_id == conversation_id,
                AuditEvent.timestamp >= message.created_at,
                # An Answer check's and a prompt improvement's row are nobody's attempt.
                AuditEvent.answer_check_message_id.is_(None),
                AuditEvent.prompt_improvement.is_(False),
            )
            .order_by(AuditEvent.timestamp.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        return False
    payloads = (
        (
            await db.execute(
                select(AgentTraceEvent.payload).where(
                    AgentTraceEvent.audit_event_id == latest,
                    AgentTraceEvent.event_type == TraceEventType.TURN_STOPPED.value,
                )
            )
        )
        .scalars()
        .all()
    )
    return any((p or {}).get("workspace_daemons_restarted") is True for p in payloads)


async def retry_eligibility(
    db: AsyncSession, conversation_id: UUID, message: Message
) -> RetryEligibility:
    """The retry rule for *message*, a user message of *conversation_id*.
    Allowed iff ALL hold:

     - it is the conversation's LATEST user message, and not an automation
       run's prompt;
     - it is still UNANSWERED: no assistant reply after it other than an
       error reply — one whose linked audit row has status ``error`` or
       ``rbac_denied`` (the read API's ``is_error``). Every other reply counts
       as an answer, fail-closed (a success, a clarifying question, a policy
       refusal, a reply with no audit id or whose audit row is not written
       yet). A consent or credential pause stores no reply;
     - its latest attempt did not end in a failure a retry cannot fix: its
       recorded ``turn_error`` code (migration 0121) is
       retryable by ``ERROR_CODE_RETRYABLE`` — the table the live frame uses
       — and its audit status is not ``rbac_denied`` (a ``profile_denied``
       turn is audited so too; it also falls out of the code table). An
       attempt with no recorded code (a pre- turn, or a pause) is not
       refused on that account;
     - its latest attempt has FINISHED, so a prompt still running on another
       connection is never run twice (``turn_may_be_running``):
       the attempt holding its claim has ended (every exit of a claimed
       attempt marks it so), or that attempt's heartbeat is stale (its
       process died), or — a prompt with no heartbeat (stored) —
       an outcome was recorded for it or it is older than
       ``CHAT_TURN_MAX_RUNNING_SECONDS``. A ↻ Retry of a failed prompt claims
       and beats again, so it is covered too; ``load_retry_target`` claims
       the prompt atomically (``claim_turn``).

     ``wrote_tools`` comes from the audit trail of the prompt's attempts (the
     audit rows after it, and the error replies' linked audit ids): every
     ``tool_called`` trace row — written only for a call that reached the MCP
     dispatch, never for a caught repeat or a refused call — whose
     payload says ``mutating: true``. None (undeterminable) when an error
     reply's audit row is missing, a ``tool_called`` row carries no
     classification (a pre- turn, or a failed classification), or no
     attempt of the prompt was audited at all.
    """
    from backend.constants import error_retryable
    from backend.db.models.governance import AgentTraceEvent

    def refuse(
        reason: str, *, may_be_running: bool = False, heartbeat_age_ms: int | None = None
    ) -> RetryEligibility:
        return RetryEligibility(
            allowed=False,
            reason=reason,
            may_be_running=may_be_running,
            wrote_tools=None,
            heartbeat_age_ms=heartbeat_age_ms,
        )

    if message.role != "user":
        return refuse("not a user message")
    latest_user_seq = (
        await db.execute(
            select(func.max(Message.sequence)).where(
                Message.conversation_id == conversation_id, Message.role == "user"
            )
        )
    ).scalar_one()
    if message.sequence != latest_user_seq:
        return refuse("not the conversation's latest user message")
    if message.automation_run_id is not None:
        return refuse("an automation run's prompt")
    # A paused turn waits for its question or its desktop
    # and is stopped, answered or resumed - never retried or continued, and it
    # is never "dead" or "still working elsewhere": it has no heartbeat.
    paused = (
        await db.execute(select(Message.turn_status).where(Message.id == message.id))
    ).scalar_one()
    if paused == TurnStatus.PAUSED.value:
        return refuse("the turn is paused")

    error_statuses = {AuditStatus.ERROR, AuditStatus.RBAC_DENIED}
    replies = (
        await db.execute(
            select(
                Message.audit_event_id,
                AuditEvent.status,
                Message.cut_off,
                Message.chain_step,
                Message.automation_run_id,
            )
            .outerjoin(AuditEvent, AuditEvent.id == Message.audit_event_id)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.sequence > message.sequence,
            )
            .order_by(Message.sequence)
        )
    ).all()
    # An answer cut off by the model's output limit is not a
    # complete answer — ↻ Retry re-runs the prompt (the partial stays stored,
    # like a failed attempt's error reply, and Continue is the other way out).
    # Only while the LATEST reply is still cut off: a Continue that finished it
    # has made it an answer.
    #
    # A CHAINED turn (several personas answered in turn, ``chain_step``) is judged by its
    # LATEST reply alone: an earlier persona's good answer is no reason to refuse a
    # Retry of the step that failed after it.
    if any(step is not None for _aid, _status, _cut, step, _run in replies):
        # Judged by the latest reply of a TURN: an automation's delivery (a run id) or a row
        # no turn wrote (no audit row) is none. A copied chain (a branch drops the audit ids)
        # has no such reply, so its latest copied one is judged.
        turn_replies = [r for r in replies if r.automation_run_id is None and r.audit_event_id]
        _aid, status, cut, _step, _run = (turn_replies or replies)[-1]
        if status not in error_statuses and not cut:
            return refuse("the message already has an answer")
    elif any(
        status not in error_statuses and not cut for _aid, status, cut, _step, _run in replies
    ):
        return refuse("the message already has an answer")

    attempts = (
        await db.execute(
            select(AuditEvent.id, AuditEvent.status)
            .where(
                AuditEvent.conversation_id == conversation_id,
                AuditEvent.timestamp >= message.created_at,
                # An Answer check's and a prompt improvement's row are nobody's attempt.
                AuditEvent.answer_check_message_id.is_(None),
                AuditEvent.prompt_improvement.is_(False),
            )
            .order_by(AuditEvent.timestamp)
        )
    ).all()
    # A Continue turn writes its own audit row after the prompt's
    # attempts, but it is not an attempt of the prompt — its failure or its
    # access refusal says nothing about whether the prompt can be re-run. It is
    # marked by an `answer_continued` trace row.
    if attempts:
        continued = set(
            (
                await db.execute(
                    select(AgentTraceEvent.audit_event_id).where(
                        AgentTraceEvent.audit_event_id.in_([a.id for a in attempts]),
                        AgentTraceEvent.event_type == TraceEventType.ANSWER_CONTINUED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        attempts = [a for a in attempts if a.id not in continued]
    if attempts and attempts[-1].status == AuditStatus.RBAC_DENIED:
        return refuse("the last attempt was refused for access")

    # The latest attempt's own record: its error code and invoked skill.
    skill_id: UUID | None = None
    last_error_code: str | None = None
    if attempts:
        latest_events = (
            (
                await db.execute(
                    select(AgentTraceEvent).where(
                        AgentTraceEvent.audit_event_id == attempts[-1].id,
                        AgentTraceEvent.event_type.in_(
                            [TraceEventType.TURN_ERROR.value, TraceEventType.GROUP_ROUTED.value]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for event in latest_events:
            payload = event.payload or {}
            if event.event_type == TraceEventType.TURN_ERROR.value:
                last_error_code = str(payload.get("code")) if payload.get("code") else None
                if not error_retryable(str(payload.get("code"))):
                    return refuse(f"the last attempt failed with {payload.get('code')!r}")
                skill_id = skill_id or _as_uuid(payload.get("skill_id"))
            elif payload.get("reason") == "skill_invoked":
                skill_id = _as_uuid(payload.get("skill_id")) or skill_id

    # An attempt may still be running somewhere — the first, or
    # a ↻ Retry of a failed one (its claim not ended, its heartbeat fresh).
    liveness = await turn_liveness(db, message, has_outcome=bool(replies) or bool(attempts))
    heartbeat_age_ms = liveness.heartbeat_age_ms
    if liveness.running:
        return refuse(
            "the prompt may still be running",
            may_be_running=True,
            heartbeat_age_ms=heartbeat_age_ms,
        )

    # --- the writes its attempts dispatched -------------------------------------
    audited = {row.id for row in attempts}
    reply_audit_ids = {aid for aid, _status, _cut, _step, _run in replies if aid is not None}
    wrote_tools: list[str] | None
    if (
        not audited
        or (reply_audit_ids - audited)
        or any(aid is None for aid, _s, _c, _st, _r in replies)
    ):
        wrote_tools = None
    else:
        calls = (
            (
                await db.execute(
                    select(AgentTraceEvent)
                    .where(
                        AgentTraceEvent.audit_event_id.in_(audited),
                        AgentTraceEvent.event_type == TraceEventType.TOOL_CALLED.value,
                    )
                    .order_by(AgentTraceEvent.timestamp, AgentTraceEvent.sequence)
                )
            )
            .scalars()
            .all()
        )
        wrote_tools = []
        seen: set[tuple[str, str]] = set()
        for call in calls:
            payload = call.payload or {}
            if "mutating" not in payload or "mcp_server_id" not in payload:
                wrote_tools = None
                break
            if payload["mutating"] is not True:
                continue
            key = (str(payload["mcp_server_id"]), str(payload.get("tool")))
            if key in seen:
                continue
            seen.add(key)
            wrote_tools.append(f"{payload.get('tool')} ({payload.get('mcp_server')})")
    # The stored calls belong to the latest attempt's own reply.
    newest = (
        await db.execute(
            select(Message.audit_event_id, Message.resume_state.is_not(None))
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.sequence > message.sequence,
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).first()
    can_resume = bool(
        newest is not None and newest[1] and attempts and newest[0] == attempts[-1].id
    )
    # An attempt that died mid-turn left its per-call checkpoint on
    # the prompt (the end of an attempt clears it) - the newest set there is.
    if (
        not can_resume
        and (
            await db.execute(
                select(Message.turn_checkpoint.is_not(None)).where(Message.id == message.id)
            )
        ).scalar_one()
    ):
        can_resume = True
    return RetryEligibility(
        allowed=True,
        reason=None,
        may_be_running=False,
        wrote_tools=wrote_tools,
        skill_id=skill_id,
        heartbeat_age_ms=heartbeat_age_ms,
        can_resume=can_resume,
        last_error_code=last_error_code,
    )


def _as_uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def read_attachment_plaintext(
    db: AsyncSession, att: MessageAttachment, user_id: UUID
) -> bytes:
    """One stored attachment's decrypted bytes. Dual-read: the ROW's own ``storage_backend`` decides
    where its ciphertext
    lives, never the process-wide ``BLOB_STORE``. Raises
    ``FileNotFoundError``/``OSError`` when a blob file is missing — each
    caller decides what that means."""
    blob_backend = StorageBackend(att.storage_backend)
    if blob_backend == StorageBackend.POSTGRES:
        # No BlobStore call: PostgresBlobStore has no location independent
        # of the row (backend/storage/postgres.py) — `data` IS the
        # ciphertext, non-NULL for a postgres row by the CHECK constraint.
        ciphertext = att.data
    else:
        # `to_thread`: a filesystem read is
        # synchronous I/O; off the event loop, or every other in-flight
        # request on this process stalls behind it.
        ciphertext = await asyncio.to_thread(
            get_blob_store_for_backend(blob_backend).get, att.object_key or ""
        )
    return await decrypt_attachment_data(db, ciphertext, user_id)


async def _latest_run_boundary_sequence(db: AsyncSession, conversation_id: UUID) -> int | None:
    """Sequence of the first message of the most recent automation run in this
    conversation, or ``None`` if the conversation has no automation-tagged
    messages at all (i.e. it is not an automation conversation)."""
    latest_run_id = (
        await db.execute(
            select(Message.automation_run_id)
            .where(
                Message.conversation_id == conversation_id,
                Message.automation_run_id.isnot(None),
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_run_id is None:
        return None
    boundary_seq = (
        await db.execute(
            select(func.min(Message.sequence)).where(
                Message.conversation_id == conversation_id,
                Message.automation_run_id == latest_run_id,
            )
        )
    ).scalar_one()
    return int(boundary_seq)


class ConversationTurnInProgressError(Exception):
    """A chat prompt cannot be stored: the conversation already has a queued or
    running turn (on this process or another).

    ``requeued``: the turn found there had lost its runner and this very call put
    it back on the queue - the caller announces it."""

    def __init__(self, *args, requeued=None) -> None:
        super().__init__(*args)
        self.requeued = requeued


async def persist_user_message(
    db: AsyncSession,
    conversation: Conversation,
    content: str,
    *,
    automation_run_id: UUID | None = None,
    with_heartbeat: bool = False,
    clear_draft: bool = True,
) -> Message:
    """Persist *content* as a user message in *conversation*, then commit.

    ``clear_draft`` (part 2): the conversation's saved composer
    draft is deleted in this same transaction, so a prompt that is kept and its
    draft's removal commit or roll back together. A caller whose prompt may
    still be taken back after this commit (a send whose uploaded files then
    fail to bind) passes False and calls ``delete_conversation_draft`` once the
    prompt is certain to stay.

    ``with_heartbeat`` (a chat turn's own prompt): the row is stored
    with its first heartbeat, so a new prompt is claimed by its turn from
    the moment it exists, under its claim token (``msg.heartbeat_claim``) —
    the heartbeat task keeps it fresh from there, and the turn ends the
    attempt on every exit (``end_turn_attempt``).

    ``await db.refresh(conversation)`` runs first: a caller can hand this
    function the SAME ``conversation`` object
    more than once across a run — the automation runner's ``for_each`` loop
    calls ``_execute_ai_step`` (and, through it, this function) once per
    iteration with the identical ``ctx.conversation`` (the MONITORING
    thread) reference, never re-fetched between iterations. If an earlier
    iteration's own write into that SAME conversation collided
    (``uq_messages_conv_seq``, absorbed gracefully inside
    ``_deliver_message``'s own savepoint) and rolled back, the object is
    left dirtied-then-expired for the rest of the run — every attribute,
    not just the ones the collision touched (a savepoint rollback expires
    every column of a dirty object; see ``_deliver_message``'s own
    docstring for the fuller "locals only" rationale this shares). A bare,
    non-``await``ed read of ``conversation.id``/``.user_id`` below would
    then raise ``MissingGreenlet`` immediately, before this function does
    any of its own work — and since this function has no savepoint of its
    own (unlike ``_deliver_message``), that crash previously escaped
    straight past whatever per-item error handling the caller had (e.g. a
    ``for_each`` loop's per-iteration ``except``), silently skipping BOTH
    this write and every step after it for that iteration, though the run
    overall still reported success (backstopped by the same rollback-then-
    close guard every other swallow site in this area relies on). A plain
    id capture would not be enough here — this function needs to MUTATE
    the live object (``.last_message_at``/``.message_count``), not just
    read its id — so an ``await``ed ``db.refresh`` (safe even on an
    already-expired object, unlike a bare attribute access) is the fix,
    same shape as ``_deliver_message``'s own ``db.refresh`` inside its
    savepoint. A harmless extra query on every OTHER caller (e.g.
    ``chat.py``'s interactive turns, which always hand this function a
    freshly-loaded, never-reused conversation).

    Note: ``refresh`` DISCARDS any unflushed change on ``conversation``
    itself (a title assigned but not yet committed would be lost) — every
    caller today commits its own conversation writes before calling this;
    keep it that way.
    """
    await db.refresh(conversation)
    if with_heartbeat:
        # ONE turn at a time per conversation, whichever
        # process runs it. The conversation row is locked until this commit, so
        # two prompts racing from two processes cannot both see "no live turn".
        await db.execute(
            select(Conversation.id).where(Conversation.id == conversation.id).with_for_update()
        )
        live_check = (
            select(Message.id)
            .where(
                Message.conversation_id == conversation.id,
                Message.role == "user",
                Message.automation_run_id.is_(None),
                live_clause(),
            )
            .limit(1)
        )
        live = (await db.execute(live_check)).first()
        if live is None:
            # A prompt of a turn whose runner died: put
            # back on the queue from its checkpoint, or - out of automatic
            # continues - ended failed (Continue stays offered), so the new
            # prompt can go. A turn put back is live again: this prompt waits.
            outcome = await requeue_dead_turns_in(db, user_scope(None, conversation.id))
            if outcome.requeued:
                conversation_id = str(conversation.id)
                await db.commit()  # (the put-back stays; the commit expires the row)
                raise ConversationTurnInProgressError(conversation_id, requeued=outcome)
        if live is not None:
            conversation_id = str(conversation.id)  # (the rollback expires the row)
            await db.rollback()
            raise ConversationTurnInProgressError(conversation_id)
    next_seq = await _next_sequence(db, conversation.id)
    encrypted = await encrypt_message_content(db, content, conversation.user_id)
    # Sending anything else makes a Continue unavailable, so the
    # stored tool calls of earlier failed attempts are dropped, not kept.
    await db.execute(
        update(Message)
        .where(
            Message.conversation_id == conversation.id,
            Message.resume_state.is_not(None),
        )
        .values(resume_state=None)
        .execution_options(synchronize_session=False)
    )
    # The same for an earlier prompt's per-call checkpoint (a turn
    # that died and was never continued).
    await db.execute(
        update(Message)
        .where(
            Message.conversation_id == conversation.id,
            Message.turn_checkpoint.is_not(None),
        )
        .values(turn_checkpoint=None)
        .execution_options(synchronize_session=False)
    )
    msg = Message(
        conversation_id=conversation.id,
        sequence=next_seq,
        role="user",
        content=encrypted,
        automation_run_id=automation_run_id,
        heartbeat_at=func.clock_timestamp() if with_heartbeat else None,
        heartbeat_claim=uuid4() if with_heartbeat else None,
        # A chat turn's prompt starts queued; the runner moves it
        # to running once the turn holds a slot.
        turn_status=TurnStatus.QUEUED.value if with_heartbeat else None,
    )
    db.add(msg)
    # A send removes the conversation's saved draft, in the
    # same transaction that stores the prompt - any device's send clears it.
    if clear_draft:
        await db.execute(
            delete(ConversationDraft).where(ConversationDraft.conversation_id == conversation.id)
        )
    conversation.last_message_at = datetime.now(UTC)
    conversation.message_count += 1
    await db.commit()
    return msg


async def delete_conversation_draft(
    db: AsyncSession, conversation_id: UUID, *, commit: bool = True
) -> None:
    """Remove the conversation's saved draft (part 2): the send that
    kept its prompt after ``persist_user_message(clear_draft=False)``. Commits
    unless ``commit=False``, which flushes only so the caller's savepoint and
    its own commit decide what is kept."""
    await db.execute(
        delete(ConversationDraft).where(ConversationDraft.conversation_id == conversation_id)
    )
    if commit:
        await db.commit()
    else:
        await db.flush()


async def discard_user_message(
    db: AsyncSession, conversation: Conversation, message: Message
) -> None:
    """Remove a just-stored user message (its attachments cascade) and undo the
    conversation's count: a turn that cannot go on after its prompt was stored
    (an uploaded file that could no longer be bound) leaves no orphan prompt.
    Commits."""
    await db.delete(message)
    conversation.message_count = max(conversation.message_count - 1, 0)
    await db.commit()


async def persist_message_attachments(
    db: AsyncSession,
    message: Message,
    raw_files: list[tuple[bytes, str]] | list[tuple[bytes, str, str | None]],
    user_id: UUID,
    *,
    origin: AttachmentOrigin = AttachmentOrigin.UPLOAD,
) -> list[MessageAttachment]:
    """Encrypt and persist a list of raw attachment bytes as ``MessageAttachment`` rows.

    ``raw_files`` is a list of either:
      * ``(raw_bytes, media_type)`` pairs (legacy / images — filename is NULL), or
      * ``(raw_bytes, media_type, filename | None)`` triples (images or documents).

    Each item is encrypted with the user's DEK and written to
    ``message_attachments`` in a single commit. *origin*
    is recorded on every row: ``upload`` for what the employee sent or a
    tool returned, ``sandbox_output`` for files an execution environment
    delivered with a reply.

    Every new attachment is written through the process-wide
    ``BlobStore`` (``backend.storage.get_blob_store_for_backend()``), never straight to ``data``:
    the row's own
    ``storage_backend``/``object_key`` are set from what the store
    actually did, so the read path can dual-read correctly even if
    ``BLOB_STORE`` changes after this row is written. ``PostgresBlobStore``
    (the only backend implemented) writes straight into the ORM
    row it is handed (``row=attachment``) and returns no ``object_key`` —
    see ``backend/storage/postgres.py``'s docstring for why that's the
    right seam for a backend with no location independent of the row
    itself.

    Returns the persisted ``MessageAttachment`` objects.
    """
    from backend.services._conversations_crypto import encrypt_attachment_data

    # Named `blob_backend`, not `backend` — this
    # module lives under the `backend` PACKAGE, and a local named exactly
    # `backend` shadows it for the rest of this function's scope; harmless
    # today (nothing here needs the package), a trap for the next edit.
    #
    # `get_blob_store_for_backend`, not `get_blob_store()` (avoids a
    # redundant second `resolve_blob_store()` call inside that function) — safe to call directly
    # here specifically
    # because `get_blob_store()`'s own startup check
    # (`BLOB_STORE=postgres` refuses to boot) already guarantees
    # `blob_backend` can never be `StorageBackend.POSTGRES` in a running
    # process; no postgres branch is needed on this WRITE path (contrast
    # the READ path in `backend.services.conversations`, which must still
    # dual-read rows written under `postgres` before this release). Every
    # real backend (only `filesystem` today) is addressed purely by
    # `key` via the honest `BlobStore` Protocol — no `row=` (`row=` was a leak specific to
    # `PostgresBlobStore`,
    # which this path never touches).
    blob_backend = resolve_blob_store()
    store = get_blob_store_for_backend(blob_backend)
    attachments: list[MessageAttachment] = []
    # A strictly increasing `created_at` per row, in upload
    # order — the server default (`now()`) is one value for the whole
    # transaction, which left a multi-file message's order unrecorded; a
    # retry (`load_retry_target`) reads the files back in this order.
    base_time = datetime.now(UTC)
    for position, item in enumerate(raw_files):
        if len(item) == 3:
            raw_bytes, media_type, filename = item  # type: ignore[misc]
        else:
            raw_bytes, media_type = item  # type: ignore[misc]
            filename = None
        encrypted_data = await encrypt_attachment_data(db, raw_bytes, user_id)
        attachment_id = uuid4()
        attachment = MessageAttachment(
            id=attachment_id,
            message_id=message.id,
            media_type=media_type,
            byte_size=len(raw_bytes),
            filename=filename,
            storage_backend=blob_backend.value,
            origin=origin.value,
            created_at=base_time + timedelta(microseconds=position),
        )
        key = build_object_key(user_id, attachment_id)
        # `to_thread`: `store.put()` is a
        # real, synchronous file write for `filesystem` — off the event
        # loop, or every concurrent chat turn on this process stalls for
        # the duration of this one attachment's disk I/O.
        attachment.object_key = await asyncio.to_thread(store.put, key, encrypted_data)
        db.add(attachment)
        attachments.append(attachment)
    await db.commit()
    return attachments


async def persist_pending_files(
    db: AsyncSession,
    *,
    user_id: UUID,
    conversation_id: UUID,
    files: list[tuple[bytes, str, str | None]],
    origin: AttachmentOrigin,
) -> list[MessageAttachment]:
    """Encrypt and store *files* ``(bytes, media_type, name)`` as PENDING
    attachments of the conversation: owned by the user, bound to
    no message yet - the files a turn delivered before it paused, which the
    attempt that writes the reply adopts. Written through the BlobStore like
    every attachment, in order (a strictly increasing ``created_at``).
    Commits."""
    from backend.services._conversations_crypto import encrypt_attachment_data

    blob_backend = resolve_blob_store()
    store = get_blob_store_for_backend(blob_backend)
    rows: list[MessageAttachment] = []
    base_time = datetime.now(UTC)
    for position, (raw_bytes, media_type, filename) in enumerate(files):
        encrypted = await encrypt_attachment_data(db, raw_bytes, user_id)
        attachment_id = uuid4()
        row = MessageAttachment(
            id=attachment_id,
            message_id=None,
            conversation_id=conversation_id,
            user_id=user_id,
            media_type=media_type,
            byte_size=len(raw_bytes),
            filename=filename,
            storage_backend=blob_backend.value,
            origin=origin.value,
            created_at=base_time + timedelta(microseconds=position),
        )
        row.object_key = await asyncio.to_thread(
            store.put, build_object_key(user_id, attachment_id), encrypted
        )
        db.add(row)
        rows.append(row)
    await db.commit()
    return rows


async def persist_pending_attachment(
    db: AsyncSession,
    *,
    user_id: UUID,
    conversation_id: UUID | None,
    data: bytes,
    media_type: str,
    filename: str | None,
) -> MessageAttachment:
    """Encrypt and store one uploaded file as a PENDING attachment: no message yet; its owner (and
    the conversation, when it exists)
    are recorded so a chat frame's ``attachment_ids`` can bind it. Written
    through the BlobStore like every attachment (the store takes the whole
    ciphertext, so the caller has buffered the file up to its cap and no
    further). Commits."""
    from backend.services._conversations_crypto import encrypt_attachment_data

    blob_backend = resolve_blob_store()
    store = get_blob_store_for_backend(blob_backend)
    attachment_id = uuid4()
    encrypted = await encrypt_attachment_data(db, data, user_id)
    attachment = MessageAttachment(
        id=attachment_id,
        message_id=None,
        conversation_id=conversation_id,
        user_id=user_id,
        media_type=media_type,
        byte_size=len(data),
        filename=filename,
        storage_backend=blob_backend.value,
        origin=AttachmentOrigin.UPLOAD.value,
    )
    attachment.object_key = await asyncio.to_thread(
        store.put, build_object_key(user_id, attachment_id), encrypted
    )
    db.add(attachment)
    await db.commit()
    return attachment


async def persist_assistant_message(
    db: AsyncSession,
    conversation: Conversation,
    content: str,
    *,
    audit_event_id: UUID | None = None,
    automation_run_id: UUID | None = None,
    suggested_prompt: str | None = None,
    save_as_suggestion: dict[str, str] | None = None,
    cut_off_reason: str | None = None,
    resume_state: str | None = None,
    user_choices: list[dict] | None = None,
    tool_results_compacted: bool = False,
    prompt_id: UUID | None = None,
    chain_step: int | None = None,
    chain_persona_id: UUID | None = None,
) -> Message:
    """Store an assistant message. *chain_step*: which step of a chained turn it is
    (1 for the second persona's bubble); 0 for the first bubble of a turn, which stores NULL
    like every message before chaining. ``None`` (a writer outside the turn's own run: a
    Stop of a paused turn, a failed resume) reads the step the turn is running off its
    prompt (*prompt_id*), so the reply lands in the right bubble. *chain_persona_id*: the
    persona that wrote the step."""
    if chain_step is None and prompt_id is not None:
        chain_step = (
            await db.execute(select(Message.chain_step).where(Message.id == prompt_id))
        ).scalar_one_or_none()
        if not chain_step:
            # No step marked on the prompt: the turn's first step, or a Retry / Continue that is
            # still queued (or whose runner died before it marked its step) - the marker is
            # cleared when an attempt ends and intake marks nothing. Where the stored replies
            # stand says which step that attempt was on, so the stopped reply keeps its bubble.
            from backend.services.chain_steps import load_chain_state

            prompt = await db.get(Message, prompt_id)
            state = (
                await load_chain_state(db, conversation.id, prompt, conversation.user_id)
                if prompt is not None
                else None
            )
            # Only a chain's own replies say a step: any other assistant row after the prompt
            # (an automation's delivery) is no step of this turn.
            if state is not None and state.chained:
                chain_step = state.step
            else:
                chain_step = 0
            if chain_step:
                chain_persona_id = chain_persona_id or state.failed_persona_id
            else:
                chain_persona_id = None
    next_seq = await _next_sequence(db, conversation.id)
    encrypted = await encrypt_message_content(db, content, conversation.user_id)
    # The secrets the turn minted (stashed on its prompt the moment they were
    # made) go with the reply that ends THAT turn: *prompt_id* names it. A reply that answers
    # no prompt (an automation's delivery) adopts nothing.
    secret_blob, secret_expiry = await message_secrets.take_pending(
        db, conversation.id, conversation.user_id, prompt_id
    )
    # The next-prompt suggestion, encrypted like the content.
    encrypted_suggestion = (
        await encrypt_message_content(db, suggested_prompt, conversation.user_id)
        if suggested_prompt
        else None
    )
    msg = Message(
        conversation_id=conversation.id,
        sequence=next_seq,
        role="assistant",
        content=encrypted,
        suggested_prompt=encrypted_suggestion,
        # The save-as chip, encrypted with the owner's key.
        save_as_suggestion=await encrypt_save_as(db, save_as_suggestion, conversation.user_id),
        # The questions the `ask_user` tool put to the employee.
        user_choices=await encrypt_user_choices(db, user_choices, conversation.user_id),
        # The reveal box's secrets, sealed with the owner's key, and when
        # they go. Never in `content`, the trace or the audit rows.
        secret_items=secret_blob,
        secret_items_expires_at=secret_expiry,
        # A failed turn's tool calls, encrypted like the content.
        resume_state=(
            await encrypt_message_content(db, resume_state, conversation.user_id)
            if resume_state
            else None
        ),
        audit_event_id=audit_event_id,
        automation_run_id=automation_run_id,
        # The answer ended on the model's output limit.
        cut_off=cut_off_reason is not None,
        cut_off_reason=cut_off_reason,
        # The run replaced some earlier tool results with stubs.
        tool_results_compacted=tool_results_compacted,
        chain_step=chain_step or None,
        chain_persona_id=chain_persona_id,
    )
    db.add(msg)
    conversation.message_count += 1
    await db.commit()
    return msg


class ContinueNotAllowed(Exception):
    """A ``continue_of`` names no message that may be continued."""


async def load_continue_target(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, message_id: UUID
) -> tuple[Message, str]:
    """The cut-off answer a ``continue_of`` turn finishes: the
    row and its decrypted text.

    Raises ``ContinueNotAllowed`` unless *message_id* is an ``assistant``
    message of *conversation_id*, a conversation *user_id* owns, that is the
    conversation's LATEST message and is still marked ``cut_off`` (a second
    tab that already continued it, or any later message, refuses it). The row
    is read ``FOR UPDATE`` so two concurrent Continue frames serialise: the
    second finds the first's result and is refused if it ended normally."""
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user_id:
        raise ContinueNotAllowed("no such conversation")
    msg = (
        await db.execute(
            select(Message)
            .where(Message.id == message_id, Message.conversation_id == conversation_id)
            .with_for_update()
            # The turn's session does not expire on commit: a row it loaded
            # before the model call must be re-read, not served stale.
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if msg is None or msg.role != "assistant":
        raise ContinueNotAllowed("not an assistant message of this conversation")
    latest_seq = (
        await db.execute(
            select(func.max(Message.sequence)).where(Message.conversation_id == conversation_id)
        )
    ).scalar_one()
    if msg.sequence != latest_seq:
        raise ContinueNotAllowed("not the conversation's latest message")
    if not msg.cut_off:
        raise ContinueNotAllowed("the answer is not cut off")
    if msg.cut_off_reason == CutOffReason.CONTEXT_WINDOW.value:
        # The conversation filled the model's context window: a Continue would
        # hit the same wall.
        raise ContinueNotAllowed("the conversation is too long for the model to continue it")
    text_plain = await try_decrypt_message_content(db, msg.content, user_id)
    if text_plain is None:
        # A Continue of an answer that cannot be read is refused
        # cleanly; ids only in the log.
        logger.warning(
            "The cut-off answer %s of conversation %s can no longer be read",
            msg.id,
            conversation_id,
        )
        raise ContinueNotAllowed("the answer can't be read")
    return msg, text_plain


async def claim_answer_prompt(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, answer_id: UUID
) -> tuple[UUID, UUID] | None:
    """Claim the prompt row a Continue of the cut-off answer *answer_id* runs on:
    a Continue has no prompt of its own, but the runner
    queue and the heartbeat live on a prompt row, so the answer's own prompt (the
    latest user message before it) is put back in ``queued`` under a fresh claim.
    ``(prompt id, claim)``; None when there is no such prompt. Raises
    ``ConversationTurnInProgressError`` when the conversation has a live turn.
    Committed. The caller queues the attempt (``enqueue_attempt``) or ends it."""
    answer = (
        await db.execute(
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == answer_id,
                Message.conversation_id == conversation_id,
                Conversation.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if answer is None:
        return None
    # One turn at a time per conversation, whichever process: lock the row, look.
    await db.execute(
        select(Conversation.id).where(Conversation.id == conversation_id).with_for_update()
    )
    live = (
        await db.execute(
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "user",
                Message.automation_run_id.is_(None),
                live_clause(),
            )
            .limit(1)
        )
    ).first()
    if live is not None:
        await db.rollback()
        raise ConversationTurnInProgressError(str(conversation_id))
    prompt_id = (
        await db.execute(
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "user",
                Message.automation_run_id.is_(None),
                Message.sequence < answer.sequence,
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if prompt_id is None:
        await db.rollback()
        return None
    token = uuid4()
    await db.execute(
        update(Message)
        .where(Message.id == prompt_id)
        .values(
            heartbeat_at=func.clock_timestamp(),
            heartbeat_ended=False,
            heartbeat_claim=token,
            turn_status=TurnStatus.QUEUED.value,
            turn_wait_reason=None,
            turn_frame_id=None,
            turn_request=None,
            turn_queued_at=None,
            turn_runner_id=None,
            turn_requeues=0,
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return prompt_id, token


async def load_active_user(db: AsyncSession, user_id: UUID):
    """The ORM row of the ACTIVE user *user_id* (a runner runs the turn of a user
    it has no session for), or None when the user is gone or deactivated."""
    from backend.db.models.identity import User

    user = await db.get(User, user_id)
    return user if user is not None and user.active else None


async def load_continue_files(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, answer: Message
) -> list[tuple[bytes, str, str | None]]:
    """The attachments of the prompt that *answer* (a cut-off assistant message)
    answers: the latest user message before it, its readable
    files as ``(bytes, media_type, filename)`` — what the Continue call
    re-attaches, so the model carries on from the same documents the first
    attempt read. Raises ``ContinueNotAllowed`` when one can no longer be
    read (finishing the answer without it would be writing blind)."""
    prompt = (
        await db.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "user",
                Message.sequence < answer.sequence,
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if prompt is None:
        return []
    try:
        return await read_message_files(db, prompt, user_id, skip_sandbox_only=True)
    except AttachmentUnreadable as exc:
        raise ContinueNotAllowed("an attachment can no longer be read") from exc


async def answer_routing_payload(db: AsyncSession, message: Message) -> dict | None:
    """The ``group_routed`` payload of the turn that wrote assistant *message*
    ``persona_id`` (plus ``persona_name`` / ``persona_icon_url``,
     ``reason`` and an invoked ``skill_id``) — which persona (and skill) a
     Continue turn runs as. ``None`` when the message has no audit id or the
     row is missing."""
    from backend.db.models.governance import AgentTraceEvent

    if message.audit_event_id is None:
        return None
    event = (
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(
                    AgentTraceEvent.audit_event_id == message.audit_event_id,
                    AgentTraceEvent.event_type == TraceEventType.GROUP_ROUTED.value,
                )
                .order_by(AgentTraceEvent.sequence)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    return dict(event.payload) if event is not None and event.payload else None


# The characters of scripts written with spaces between words (Latin with its
# accented range, Greek, Cyrillic, digits) and the punctuation that ends a word
# or a clause. ``packages/chat-core/src/retry.ts`` spells the same two sets.
_WORD_CHARS = "A-Za-z0-9\u00c0-\u024f\u0370-\u03ff\u0400-\u04ff"
_STARTS_A_WORD = re.compile(f"[{_WORD_CHARS}]")
_ENDS_A_WORD = re.compile(f"[{_WORD_CHARS}.,;:!?)\\]}}\"'%\u00bb\u201d\u2019]")


def join_continuation(partial: str, continuation: str) -> str:
    """The boundary rule of a Continue (``joinContinuation`` in
    ``packages/chat-core/src/retry.ts`` is the same rule): one space is
    inserted when the partial ends in a word character or a closing
    punctuation mark and the continuation starts with a letter or digit of a
    script written with spaces — a model that starts the next word without its
    leading space would otherwise glue it to the last one. Nothing is inserted
    after whitespace, an opening bracket, a dash or a markdown mark, before
    punctuation or whitespace, or around CJK text. A cut in the middle of a
    word (the instruction asks the model to carry on mid-word) cannot be told
    from a cut at the end of one, so that rare split reads as two words."""
    if (
        partial
        and continuation
        and _ENDS_A_WORD.fullmatch(partial[-1])
        and _STARTS_A_WORD.fullmatch(continuation[0])
    ):
        return f"{partial} {continuation}"
    return partial + continuation


async def append_to_assistant_message(
    db: AsyncSession,
    message: Message,
    *,
    user_id: UUID,
    current_text: str,
    continuation: str,
    cut_off_reason: str | None,
) -> str:
    """Append a Continue turn's *continuation* to the stored assistant
    *message*: ONE answer, re-encrypted whole, its ``cut_off``
    marker set from *cut_off_reason* (cleared when ``None`` — the continuation
    ended normally; set when it was cut off again). The two parts are joined by
    ``join_continuation``. The next-prompt suggestion is cleared: the
    answer it was written for has changed (sending anything makes it stale).
    Returns the combined text."""
    combined = join_continuation(current_text, continuation)
    message.content = await encrypt_message_content(db, combined, user_id)
    message.cut_off = cut_off_reason is not None
    message.cut_off_reason = cut_off_reason
    # A stored Answer check reviewed the shorter text: it goes (a new one may be run).
    from backend.services.answer_checks import drop_for_message

    await drop_for_message(db, message.id)
    message.suggested_prompt = None
    message.save_as_suggestion = None
    # The reply changed under the owner's eyes (or not) -
    # it is new again, so the seen marker is cleared (the sidebar dot of the
    # Continue's outcome is lit until the conversation is seen).
    await db.execute(
        update(Conversation)
        .where(Conversation.id == message.conversation_id)
        .values(last_seen_message_id=None)
    )
    await db.commit()
    return combined


async def copy_messages_into(
    db: AsyncSession,
    new_conv: Conversation,
    msg_rows: list[Message],
    user_id: UUID,
    *,
    carry_answer_state: bool = False,
) -> dict[UUID, Message]:
    """Copy *msg_rows* (oldest first) and their attachments into *new_conv*,
    renumbered ``1..n``; returns ``{source message id: copy}``.

    The one copy routine behind both branches (a run out of an automation's
    conversation, and "Branch" under an answer). Ciphertext is copied verbatim
    (same owner, same key); ``audit_event_id`` and ``automation_run_id`` are
    never copied; an attachment is a real copy of its bytes, never a shared
    reference (see the comment at the copy). With *carry_answer_state* the
    per-message display state the thread reads back is kept too: the cut-off
    marker, the compaction note, the ``ask_user`` answers and whether a reply was
    a failure or a clarifying question (``copied_answer_status``). Nothing about a
    turn in flight (``turn_*``, ``resume_state``), a suggestion or a minted
    secret is ever copied.
    """
    msg_ids = [m.id for m in msg_rows]
    att_rows = (
        (
            await db.execute(
                select(MessageAttachment)
                .where(MessageAttachment.message_id.in_(msg_ids))
                # Source order: the order the copies are given
                # below, one strictly increasing `created_at` each.
                .order_by(MessageAttachment.created_at, MessageAttachment.id)
            )
        )
        .scalars()
        .all()
        if msg_ids
        else []
    )
    attachments_by_message: dict[UUID, list[MessageAttachment]] = {}
    for att in att_rows:
        attachments_by_message.setdefault(att.message_id, []).append(att)

    # What a reply was, per the source's audit row (the copy has none): kept on
    # the copied row, so a failed reply or a clarifying question stays one.
    kept_status: dict[UUID, str] = {}
    if carry_answer_state:
        audit_ids = {m.audit_event_id for m in msg_rows if m.audit_event_id is not None}
        by_audit = (
            {
                row.id: row.status
                for row in (
                    await db.execute(
                        select(AuditEvent.id, AuditEvent.status).where(AuditEvent.id.in_(audit_ids))
                    )
                ).all()
            }
            if audit_ids
            else {}
        )
        for m in msg_rows:
            status = by_audit.get(m.audit_event_id) if m.audit_event_id is not None else None
            if status in (AuditStatus.ERROR, AuditStatus.RBAC_DENIED):
                kept_status[m.id] = CopiedAnswerStatus.ERROR.value
            elif status == AuditStatus.CLARIFICATION_REQUESTED:
                kept_status[m.id] = CopiedAnswerStatus.CLARIFICATION.value
            elif status in (AuditStatus.POLICY_BLOCKED, AuditStatus.SKILL_UNAVAILABLE):
                kept_status[m.id] = CopiedAnswerStatus.NOT_CHECKABLE.value
            elif m.copied_answer_status is not None:
                kept_status[m.id] = m.copied_answer_status
    # The persona that wrote each answer: the source's routed trace, else the
    # source row's own value (a branch of a branch), only while the persona exists.
    persona_of: dict[UUID, UUID] = {}
    if carry_answer_state:
        audit_ids = {m.audit_event_id for m in msg_rows if m.audit_event_id is not None}
        routed: dict[UUID, UUID] = {}
        if audit_ids:
            for ev in (
                await db.execute(
                    select(AgentTraceEvent)
                    .where(
                        AgentTraceEvent.audit_event_id.in_(audit_ids),
                        AgentTraceEvent.event_type == TraceEventType.GROUP_ROUTED.value,
                    )
                    .order_by(AgentTraceEvent.audit_event_id, AgentTraceEvent.sequence)
                )
            ).scalars():
                raw = (ev.payload or {}).get("persona_id")
                try:
                    routed[ev.audit_event_id] = UUID(str(raw))
                except (ValueError, TypeError):
                    pass
        wanted: dict[UUID, UUID] = {}
        for m in msg_rows:
            if m.role != "assistant":
                continue
            pid = routed.get(m.audit_event_id) if m.audit_event_id is not None else None
            pid = pid or m.chain_persona_id or m.copied_persona_id
            if pid is not None:
                wanted[m.id] = pid
        if wanted:
            live = set(
                (await db.execute(select(Persona.id).where(Persona.id.in_(set(wanted.values())))))
                .scalars()
                .all()
            )
            persona_of = {mid: pid for mid, pid in wanted.items() if pid in live}
    copies: dict[UUID, Message] = {}
    for i, src_msg in enumerate(msg_rows, start=1):
        new_msg = Message(
            conversation_id=new_conv.id,
            sequence=i,
            role=src_msg.role,
            content=src_msg.content,  # ciphertext copied verbatim (same owner DEK)
            created_at=src_msg.created_at,  # preserve the real timestamps
            automation_run_id=None,  # ordinary conversation — no run tagging
            audit_event_id=None,  # decoupled from the source's audit record
        )
        if carry_answer_state:
            new_msg.cut_off = src_msg.cut_off
            new_msg.cut_off_reason = src_msg.cut_off_reason
            new_msg.tool_results_compacted = src_msg.tool_results_compacted
            new_msg.user_choices = src_msg.user_choices
            new_msg.copied_answer_status = kept_status.get(src_msg.id)
            new_msg.copied_persona_id = persona_of.get(src_msg.id)
            if src_msg.role == "assistant":
                # Which bubble of a chained turn it is: a reload of the branch must not
                # read the later bubbles as retries of the first.
                new_msg.chain_step = src_msg.chain_step
        copies[src_msg.id] = new_msg
        db.add(new_msg)
        await db.flush()  # assign new_msg.id for attachment FKs
        # Like `persist_message_attachments`, each copied row
        # gets a strictly increasing `created_at` in source order — one
        # transaction's `now()` default would tie them and lose the order a
        # retry (`load_retry_target`) reads back.
        att_base_time = datetime.now(UTC)
        for att_position, src_att in enumerate(attachments_by_message.get(src_msg.id, [])):
            # Copying `object_key` verbatim would make the new
            # row point at the SAME external object as the source, so a
            # non-`postgres` row gets a GENUINE deep copy instead — read
            # the source's ciphertext through its own backend and
            # `put()` it again under a brand-new key, so deleting either
            # conversation's attachments (`delete_attachment_blobs`) never
            # deletes the other's still-live file out from under it.
            # `postgres` keeps the behaviour unchanged: `data` is
            # already duplicated bytes on THIS row (a real independent
            # copy the moment this INSERT lands), so no store round-trip
            # is needed.
            new_att_id = uuid4()
            backend = StorageBackend(src_att.storage_backend)
            if backend == StorageBackend.POSTGRES:
                data = src_att.data
                object_key = None
            else:
                # `to_thread`: a real
                # file read + write for `filesystem`, off the event loop.
                store = get_blob_store_for_backend(backend)
                ciphertext = await asyncio.to_thread(store.get, src_att.object_key)
                new_key = build_object_key(user_id, new_att_id)
                data = None
                object_key = await asyncio.to_thread(store.put, new_key, ciphertext)
            db.add(
                MessageAttachment(
                    id=new_att_id,
                    message_id=new_msg.id,
                    media_type=src_att.media_type,
                    data=data,
                    storage_backend=src_att.storage_backend,
                    object_key=object_key,
                    byte_size=src_att.byte_size,
                    filename=src_att.filename,
                    origin=src_att.origin,
                    created_at=att_base_time + timedelta(microseconds=att_position),
                )
            )
    if carry_answer_state:
        from backend.services.answer_checks import copy_done

        await copy_done(db, copies, user_id)
    return copies


async def branch_conversation_from_run(
    db: AsyncSession,
    *,
    source_conversation_id: UUID,
    automation_run_id: UUID,
    user_id: UUID,
    title: str,
    branched_from_automation_id: UUID | None,
) -> Conversation | None:
    """Copy one automation run's messages into a new, ordinary conversation.

    Returns the new :class:`Conversation`, or ``None`` if
    ``source_conversation_id`` has no messages tagged with
    ``automation_run_id`` (unknown run — the caller should 404). Ownership of
    the source conversation must already be verified by the caller.

    The new conversation is fully ordinary: no ``automation_id`` (it's not an
    automation's conversation), and its copied messages get
    ``automation_run_id=None`` — so it falls back to the normal token-capped
    ``load_history_for_llm`` history (not the run-boundary rule) and, because
    interactive chat never sets the read-only autonomy ceiling (that's set
    only by ``backend.automations.runner.ceiling_context("read_only")``),
    it runs under the caller's ordinary full RBAC with no special-casing
    required here.

    Copied messages also get ``audit_event_id=None`` — this is a
    *conversation* copy, not an *audit* copy. The source run's
    ``audit_tool_calls``/trace-event/``audit_tool_call_steps`` rows are left
    exactly where they are, attached only to the original run.

    Ciphertext is copied directly (``content``/attachment ``data`` bytes,
    verbatim) rather than decrypted-and-re-encrypted: the new conversation is
    owned by the SAME user, so the per-user DEK
    (``backend.services._conversations_crypto.derive_user_dek(user_id)``) is unchanged
    and the existing ciphertext is already valid for it. This avoids ever
    decrypting one user's data just to re-encrypt it for the same user, and
    is cheaper than a round-trip through pgcrypto. Attachment rows are
    likewise duplicated (new rows, copied ciphertext) rather than shared, so
    deleting either conversation's messages only cascades that conversation's
    own attachments (``message_attachments.message_id`` is
    ``ON DELETE CASCADE`` on ``messages.id``).
    """
    msg_rows = (
        (
            await db.execute(
                select(Message)
                .where(
                    Message.conversation_id == source_conversation_id,
                    Message.automation_run_id == automation_run_id,
                )
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )
    if not msg_rows:
        return None

    new_conv = Conversation(
        user_id=user_id,
        branched_from_automation_id=branched_from_automation_id,
        message_count=len(msg_rows),
    )
    new_conv.title = await encrypt_message_content(db, title, user_id)
    db.add(new_conv)
    await db.flush()  # assign new_conv.id

    await copy_messages_into(db, new_conv, msg_rows, user_id)

    new_conv.last_message_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(new_conv)
    return new_conv


async def branch_conversation_from_answer(
    db: AsyncSession,
    *,
    source: Conversation,
    answer: Message,
    user_id: UUID,
    title: str,
) -> Conversation:
    """A new conversation holding every message of *source* up to and including
    the assistant message *answer*, owned by the same user.

    The caller has verified that *source* is the caller's and that *answer* is
    a finished answer of it. The original is not touched. What the copy gets,
    and what it does not:

    - the messages (``copy_messages_into``: ciphertext verbatim, attachments
      genuinely copied, ``audit_event_id`` dropped, so no usage line and no
      trace on the copy) with their cut-off marker, compaction note and
      ``ask_user`` answers;
    - the persona selection, in the same order;
    - the rolling summary only when it covers nothing past *answer* (its
      ``summary_through_sequence`` and the sequence of the "summarised" line
      both at or before it), with its cursors mapped to the copy's numbering;
      otherwise none, and the next turn writes a fresh one. A summary of
      messages the copy does not hold would tell the model about a future that
      never happened in it;
    - ``last_seen_message_id`` set to the copied *answer*: the employee opens
      the branch at that answer, so it carries no unseen-answer dot;
    - NOT the saved draft, a pending clarification, a pin, minted secrets
      (``secret_items``), suggestions, nor anything of a turn in flight.
    """
    msg_rows = list(
        (
            await db.execute(
                select(Message)
                .where(
                    Message.conversation_id == source.id,
                    Message.sequence <= answer.sequence,
                )
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )
    new_conv = Conversation(
        user_id=user_id,
        branched_from_conversation_id=source.id,
        message_count=len(msg_rows),
    )
    new_conv.title = await encrypt_message_content(db, title, user_id)
    db.add(new_conv)
    await db.flush()

    copies = await copy_messages_into(db, new_conv, msg_rows, user_id, carry_answer_state=True)
    new_sequence = {m.sequence: copies[m.id].sequence for m in msg_rows}
    new_conv.last_seen_message_id = copies[answer.id].id

    if (
        source.rolling_summary is not None
        and source.summary_through_sequence is not None
        and source.summary_through_sequence <= answer.sequence
        and (
            source.summary_marker_sequence is None
            or source.summary_marker_sequence <= answer.sequence
        )
    ):
        new_conv.rolling_summary = source.rolling_summary  # ciphertext, same owner key
        new_conv.summary_through_sequence = new_sequence.get(
            source.summary_through_sequence, source.summary_through_sequence
        )
        new_conv.summary_marker_sequence = (
            new_sequence.get(source.summary_marker_sequence)
            if source.summary_marker_sequence is not None
            else None
        )
        new_conv.summary_updated_at = source.summary_updated_at

    for sel in (
        (
            await db.execute(
                select(ConversationPersona)
                .where(ConversationPersona.conversation_id == source.id)
                .order_by(ConversationPersona.position, ConversationPersona.created_at)
            )
        )
        .scalars()
        .all()
    ):
        db.add(
            ConversationPersona(
                conversation_id=new_conv.id, persona_id=sel.persona_id, position=sel.position
            )
        )

    new_conv.last_message_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(new_conv)
    return new_conv


async def set_pending_clarification(
    db: AsyncSession,
    conversation: Conversation,
    *,
    original_message: str,
    question: str,
) -> None:
    conversation.pending_clarification = {
        "original_message": original_message,
        "question": question,
    }
    await db.commit()


async def clear_pending_clarification(db: AsyncSession, conversation: Conversation) -> None:
    conversation.pending_clarification = None
    await db.commit()


async def _next_sequence(db: AsyncSession, conversation_id: UUID) -> int:
    row = (
        await db.execute(
            select(func.coalesce(func.max(Message.sequence), 0)).where(
                Message.conversation_id == conversation_id
            )
        )
    ).scalar_one()
    return int(row) + 1


async def reap_expired_conversations(db: AsyncSession) -> int:
    """Delete conversations older than the configured retention window. Returns count deleted.

    Moved verbatim from ``backend/conversations/reaper.py`` — same
    single-session, one-DELETE, one-commit shape. The caller
    (``backend.conversations.reaper.run_conversation_reaper_loop``) owns the
    session and its transaction boundary; this function only holds the query.

    attachment blob refs under the conversations about
    to be swept are collected (chunked, best-effort — see
    ``collect_attachment_blob_refs``) BEFORE the DELETE below runs its
    cascade; the actual ``BlobStore.delete`` calls happen AFTER that
    DELETE commits (see ``delete_attachment_blobs``'s
    own docstring for why that ordering matters).
    """
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None or cfg.conversation_retention_days is None:
        return 0

    threshold = datetime.now(UTC) - timedelta(days=cfg.conversation_retention_days)
    expiring_ids = (
        (await db.execute(select(Conversation.id).where(Conversation.last_message_at < threshold)))
        .scalars()
        .all()
    )
    refs = await collect_attachment_blob_refs(db, expiring_ids)
    # Their environment sessions cascade away with them;
    # the sandboxes are deleted after the commit (no transaction is open
    # while the runner works).
    sandboxes = await environment_sessions.live_sandboxes_for_conversations(db, expiring_ids)
    # Exactly the conversations read above, so the attachment
    # refs and the sandboxes collected match what is deleted.
    result = await db.execute(
        Conversation.__table__.delete().where(Conversation.id.in_(list(expiring_ids)))
    )
    await db.commit()
    await asyncio.to_thread(delete_attachment_blobs, refs)
    await environment_sessions.remove_sandboxes(
        sandboxes, EnvironmentSessionEndReason.CONVERSATION_DELETED
    )
    deleted = result.rowcount or 0
    if deleted > 0:
        logger.info(
            "Conversation reaper: removed %d conversations older than %d days",
            deleted,
            cfg.conversation_retention_days,
        )
    return deleted
