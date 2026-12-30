"""Service layer for a user's own conversations.

Moved behaviour-preserving out of ``backend/api/conversations.py``, which was
the last genuine bypass of the conversation domain — it built its own
``Conversation``/``Message``/``MessageAttachment`` queries rather than going
through ``backend/services/_conversations_persistence.py`` (relocated there
from ``backend/conversations/persistence.py``).

**The ownership check is why this is worth doing.** Before this module, the rule
"a user may only see their own conversations" was written out **four separate
times** in the router — ``conv is None or conv.user_id != user.id`` in the get,
patch and delete handlers, plus ``load_conversation_owned_by`` in the branch
handler. That is the RBAC boundary for user data, and four copies is four
chances for a new endpoint to omit one. It now lives in ``_owned_or_404`` and
every operation goes through it.

**These functions take a ``user_id``, not an ``Actor``.** The admin services take
``Actor`` because ``actor.id`` feeds ``write_admin_action`` and their callers
have already loaded a role for the admin check. These are user-scoped data reads
that write no admin audit rows and never branch on role, so building an ``Actor``
would mean an extra query per request purely to satisfy a type. ``user_id`` keeps
the ORM out of the caller — which is the rule's actual purpose — without that
cost.

Transport-agnostic per the service contract: raises ``NotFoundError``, never
``HTTPException``. The router maps it to a 404.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, bindparam, delete, desc, func, outerjoin, select
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.constants import (
    MAX_CONVERSATION_TITLE_LENGTH,
    PERSONA_REPICK_MONITORING_DETAIL,
    PERSONA_SELECTION_FIXED_DETAIL,
    PERSONA_SELECTION_UNAVAILABLE_DETAIL,
    USAGE_EXCLUDED_AGENT_PURPOSES,
)
from backend.conversations.attachments import is_sandbox_only_media_type
from backend.db.constants import (
    AttachmentOrigin,
    AuditStatus,
    CopiedAnswerStatus,
    EnvironmentSessionEndReason,
    StorageBackend,
    TraceEventType,
    TurnStatus,
)
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
)
from backend.db.models.conversations import (
    Conversation,
    ConversationDraft,
    Message,
    MessageAttachment,
)
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.personas import Persona
from backend.schemas.conversations import (
    AdminUserConversationsSummary,
    ConversationDetail,
    ConversationDraftOut,
    ConversationPersonasResult,
    ConversationSummary,
    ConversationSummaryTextOut,
    MessageFileOut,
    MessageImageOut,
    MessageOut,
    MessagePersonaOut,
    MessageRetryOut,
    MessageRunRetryOut,
    TraceEventOut,
)
from backend.schemas.usage import ConversationUsageModelOut, ConversationUsageOut
from backend.services import answer_checks, environment_sessions, message_secrets
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_many,
    try_decrypt_message_content,
)
from backend.services._conversations_persistence import (
    _latest_run_boundary_sequence,
    branch_conversation_from_answer,
    branch_conversation_from_run,
    collect_attachment_blob_refs,
    delete_attachment_blobs,
    latest_attempt_restarted_daemons,
    load_conversation_owned_by,
    read_attachment_plaintext,
    retry_eligibility,
)
from backend.services._conversations_personas import (
    is_monitoring_conversation,
    personas_by_conversation,
    replace_conversation_personas,
    resolve_validated_persona_selection,
    selection_state,
)
from backend.services._session import session
from backend.services.automation_names import effective_name
from backend.services.automation_run_actions import actions_for_thread_runs
from backend.services.conversation_activity import activities_for, with_runner
from backend.services.conversation_summary import read_summary_text
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.save_as_suggestion import parse_save_as
from backend.services.usage_boxes import NO_USAGE, UsageBoxes
from backend.services.usage_totals import answer_usages
from backend.services.user_choices import read_user_choices
from backend.storage import get_blob_store_for_backend

logger = logging.getLogger(__name__)


async def _owned_or_404(db: AsyncSession, conversation_id: UUID, user_id: UUID) -> Conversation:
    """The single ownership gate for user conversations.

    A conversation belonging to someone else is reported as **not found**, not
    as forbidden — the caller must not be able to distinguish "exists but is
    not yours" from "does not exist", which would leak the existence of other
    users' conversations by id.
    """
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user_id:
        raise NotFoundError("Conversation not found")
    return conv


async def _decrypt_title(db: AsyncSession, conv: Conversation, user_id: UUID) -> str | None:
    """The title; ``None`` (what an untitled conversation shows) when there is
    none or it cannot be read."""
    if conv.title is None:
        return None
    title = await try_decrypt_message_content(db, conv.title, user_id)
    if title is None:
        logger.warning("The title of conversation %s can no longer be read", conv.id)
    return title


async def _decrypt_titles(
    db: AsyncSession, convs: list[Conversation], user_id: UUID
) -> dict[UUID, str | None]:
    """``{conversation id: title}``; ``None`` for an untitled conversation and
    for a title that cannot be read (one WARNING for the page)."""
    titled = [c for c in convs if c.title is not None]
    plain = await try_decrypt_many(db, [c.title for c in titled], user_id)
    out: dict[UUID, str | None] = {c.id: None for c in convs}
    bad: list[UUID] = []
    for c, t in zip(titled, plain, strict=True):
        out[c.id] = t
        if t is None:
            bad.append(c.id)
    if bad:
        logger.warning(
            "The title of %d conversation(s) can no longer be read: %s",
            len(bad),
            [str(i) for i in bad],
        )
    return out


async def list_conversations(
    user_id: UUID, *, limit: int = 20, before: datetime | None = None
) -> list[ConversationSummary]:
    """List the user's conversations, newest first, pinned first.

    The two outer joins are deliberate and stay in one statement: one tells the
    client whether a conversation belongs to an automation — via
    ``AutomationInstance.conversation_id`` (the instance's
    own monitoring thread — migration 0094 dropped ``Automation.conversation_id``,
    the blueprint-wide column this used to join on), the other — aliased,
    because a conversation can be both an automation's OWN conversation and
    separately branched FROM another automation's run — resolves the branch
    provenance name. Splitting them would reintroduce an N+1.

    A THIRD outer join
    resolves whether this conversation is a DELIVERY thread — previously
    invisible: only the always-on monitoring join above ever set
    ``automation_id``, so a ``per_run``/``single`` delivery conversation
    carried no automation linkage at all (a standing, documented gap; see
    ``ARCHITECTURE.md``'s Automations section). ``automation_run_deliveries``
    joined through ``automation_runs``/``automation_instances`` resolves the
    delivering automation's id; a RANKED subquery (``row_number() over
    (partition by conversation_id order by started_at desc)``, kept to
    ``rn == 1``) is required, not a plain join, because a "single"-mode
    delivery conversation is reused across MANY runs — a plain join would
    duplicate that one conversation's row once per run it ever received a
    delivery for. Only the MOST RECENT run's id is surfaced
    (``ConversationSummary.automation_run_id``) — the sidebar shows "the"
    delivery thread, not a list of every run that ever posted to it.
    ``automation_id`` on the response is populated from WHICHEVER join hit
    (monitoring or delivery — a conversation is never both); the two are
    told apart by whether ``automation_run_id`` is also set (see that
    field's own docstring on ``ConversationSummary``).
    """
    async with session() as db:
        return await summaries_query(db, user_id, before=before, limit=limit)


async def summaries_query(
    db: AsyncSession,
    user_id: UUID,
    *,
    ids: list[UUID] | None = None,
    before: datetime | None = None,
    limit: int | None = None,
) -> list[ConversationSummary]:
    """The summary rows behind ``list_conversations`` — and, with *ids*, the
    sidebar groups' pages (``conversation_groups``): the same
    joins and fields, restricted to those of the caller's own conversations.
    Newest first, pinned first (callers re-order by *ids* when they need to)."""
    BranchSource = aliased(Automation)
    BranchConversation = aliased(Conversation)

    ranked_deliveries = (
        select(
            AutomationRunDelivery.conversation_id.label("conversation_id"),
            AutomationRun.id.label("run_id"),
            AutomationInstance.blueprint_id.label("automation_id"),
            func.row_number()
            .over(
                partition_by=AutomationRunDelivery.conversation_id,
                order_by=AutomationRun.started_at.desc(),
            )
            .label("rn"),
        )
        .select_from(AutomationRunDelivery)
        .join(AutomationRun, AutomationRun.id == AutomationRunDelivery.run_id)
        .join(AutomationInstance, AutomationInstance.id == AutomationRun.instance_id)
    ).subquery()
    latest_delivery = (
        select(
            ranked_deliveries.c.conversation_id,
            ranked_deliveries.c.run_id,
            ranked_deliveries.c.automation_id,
        )
        .where(ranked_deliveries.c.rn == 1)
        .subquery()
    )

    q = (
        select(
            Conversation,
            AutomationInstance.blueprint_id,
            BranchSource.display_name,
            BranchConversation.title,
            latest_delivery.c.run_id,
            latest_delivery.c.automation_id,
        )
        .select_from(
            outerjoin(
                Conversation,
                AutomationInstance,
                AutomationInstance.conversation_id == Conversation.id,
            )
            .outerjoin(BranchSource, BranchSource.id == Conversation.branched_from_automation_id)
            .outerjoin(
                BranchConversation,
                and_(
                    BranchConversation.id == Conversation.branched_from_conversation_id,
                    BranchConversation.user_id == user_id,
                ),
            )
            .outerjoin(latest_delivery, latest_delivery.c.conversation_id == Conversation.id)
        )
        .where(Conversation.user_id == user_id)
    )
    if ids is not None:
        q = q.where(Conversation.id.in_(ids))
    if before is not None:
        q = q.where(Conversation.last_message_at < before)
    q = q.order_by(desc(Conversation.pinned), desc(Conversation.last_message_at))
    if limit is not None:
        q = q.limit(limit)
    rows = (await db.execute(q)).all()

    # Every row's sidebar dot, in one statement.
    activities = with_runner(user_id, await activities_for(db, user_id, [r.id for r, *_ in rows]))

    # Batched persona-chip lookup — one query for the
    # whole page, not one per conversation.
    personas_map = await personas_by_conversation(db, user_id, [r.id for r, *_ in rows])

    # The titles in one batch (one statement on a clean page; one
    # savepointed decrypt per title only when one of them cannot be read).
    titles = await _decrypt_titles(db, [r for r, *_ in rows], user_id)
    # The source titles of the conversations branched from another one.
    source_titles = await try_decrypt_many(
        db, [t for _r, _a, _n, t, *_ in rows if t is not None], user_id
    )
    source_title_iter = iter(source_titles)
    summaries = []
    for (
        r,
        monitoring_automation_id,
        branched_from_automation_name,
        branch_source_title,
        delivery_run_id,
        delivery_automation_id,
    ) in rows:
        source_title = next(source_title_iter) if branch_source_title is not None else None
        summaries.append(
            ConversationSummary(
                id=r.id,
                created_at=r.created_at,
                last_message_at=r.last_message_at,
                message_count=r.message_count,
                title=titles[r.id],
                pinned=r.pinned,
                activity=activities.get(r.id),
                automation_id=monitoring_automation_id or delivery_automation_id,
                automation_run_id=delivery_run_id,
                is_monitoring=monitoring_automation_id is not None,
                branched_from_automation_id=r.branched_from_automation_id,
                branched_from_automation_name=branched_from_automation_name,
                branched_from_conversation_id=r.branched_from_conversation_id,
                branched_from_conversation_title=source_title,
                personas=personas_map.get(r.id, []),
            )
        )
    return summaries


async def _read_draft(
    db: AsyncSession, conversation_id: UUID, user_id: UUID
) -> ConversationDraftOut | None:
    row = await db.get(ConversationDraft, conversation_id)
    if row is None:
        return None
    text = await try_decrypt_message_content(db, row.content, user_id)
    if text is None:
        logger.warning("The saved draft of conversation %s can no longer be read", conversation_id)
        return None
    return ConversationDraftOut(text=text, updated_at=row.updated_at)


async def save_draft(user_id: UUID, conversation_id: UUID, text: str) -> ConversationDraftOut:
    """Save (replace) the conversation's composer draft (part 2).
    ``NotFoundError`` for a conversation that is not the caller's."""
    async with session() as db:
        await _owned_or_404(db, conversation_id, user_id)
        encrypted = await encrypt_message_content(db, text, user_id)
        stmt = pg_insert(ConversationDraft).values(
            conversation_id=conversation_id, user_id=user_id, content=encrypted
        )
        saved_at = (
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=[ConversationDraft.conversation_id],
                    set_={"content": stmt.excluded.content, "updated_at": func.now()},
                ).returning(ConversationDraft.updated_at)
            )
        ).scalar_one()
        await db.commit()
        return ConversationDraftOut(text=text, updated_at=saved_at)


async def delete_draft(user_id: UUID, conversation_id: UUID) -> None:
    """Remove the conversation's draft; nothing to remove is fine. ``NotFoundError`` for a
    conversation that is not the caller's."""
    async with session() as db:
        conv = await _owned_or_404(db, conversation_id, user_id)
        await db.execute(
            delete(ConversationDraft).where(ConversationDraft.conversation_id == conv.id)
        )
        await db.commit()


async def get_conversation_detail(
    user_id: UUID,
    conversation_id: UUID,
    visibility: UsageBoxes = NO_USAGE,
) -> ConversationDetail:
    """Full conversation with messages, trace events, error flags and attachments.

    Spans three domains in one read — conversations, governance (trace + audit
    rows for the detailed view) and attachments. The trace/audit lookups are
    bulk-loaded by ``audit_event_id`` and the attachments by ``message_id``
    specifically to avoid N+1 per message; keep them that way.

    *visibility* is what the caller may see of each assistant
    answer's model names, tokens and estimated cost, decided by the caller's own
    account (``backend.services.usage_view.visibility_of``): no box on (the default
    here) attaches no usage at all.
    """
    async with session() as db:
        conv = await _owned_or_404(db, conversation_id, user_id)

        msg_rows = (
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )

        audit_ids = [m.audit_event_id for m in msg_rows if m.audit_event_id is not None]
        usage_by_audit: dict[UUID, dict | None] = {}
        trace_map: dict[UUID, list[TraceEventOut]] = {}
        error_audit_ids: set[UUID] = set()
        clarification_audit_ids: set[UUID] = set()
        if audit_ids:
            evt_rows = (
                (
                    await db.execute(
                        select(AgentTraceEvent)
                        .where(AgentTraceEvent.audit_event_id.in_(audit_ids))
                        .order_by(AgentTraceEvent.audit_event_id, AgentTraceEvent.sequence)
                    )
                )
                .scalars()
                .all()
            )
            for evt in evt_rows:
                out = TraceEventOut.model_validate(evt, from_attributes=True)
                # An `llm_step_models` row's token usage is
                # DEBUG-only — streamed live to a DEBUG turn, never returned
                # on reload (like the stream-only debug payloads); the
                # stored row keeps it for the admin audit trace.
                if evt.event_type == TraceEventType.LLM_STEP_MODELS and out.payload:
                    out = out.model_copy(
                        update={"payload": {k: v for k, v in out.payload.items() if k != "usage"}}
                    )
                # A `service_call` row's `admin` part (the
                # service's log lines, a crash's message and traceback) is for
                # admins only - stored, never streamed, never reloaded here.
                if evt.event_type == TraceEventType.SERVICE_CALL and out.payload:
                    out = out.model_copy(
                        update={"payload": {k: v for k, v in out.payload.items() if k != "admin"}}
                    )
                trace_map.setdefault(evt.audit_event_id, []).append(out)

            audit_rows = (
                (await db.execute(select(AuditEvent).where(AuditEvent.id.in_(audit_ids))))
                .scalars()
                .all()
            )
            usage_by_audit = await answer_usages(db, audit_ids, user_id, visibility)
            error_audit_ids = {
                r.id for r in audit_rows if r.status in (AuditStatus.ERROR, AuditStatus.RBAC_DENIED)
            }
            clarification_audit_ids = {
                r.id for r in audit_rows if r.status == AuditStatus.CLARIFICATION_REQUESTED
            }

        # One batch for everything the reload decrypts apart from attachments
        #: the title, the saved draft, the newest message's suggested
        # prompt and every message. Clean: one statement. A damaged value: the
        # per-value savepointed path, only then.
        draft_row = await db.get(ConversationDraft, conv.id)
        last_msg = msg_rows[-1] if msg_rows else None
        batch: list[bytes] = [m.content for m in msg_rows]
        title_at = suggested_at = save_as_at = draft_at = None
        if conv.title is not None:
            title_at = len(batch)
            batch.append(conv.title)
        if last_msg is not None and last_msg.suggested_prompt is not None:
            suggested_at = len(batch)
            batch.append(last_msg.suggested_prompt)
        if last_msg is not None and last_msg.save_as_suggestion is not None:
            save_as_at = len(batch)
            batch.append(last_msg.save_as_suggestion)
        if draft_row is not None:
            draft_at = len(batch)
            batch.append(draft_row.content)
        decrypted = await try_decrypt_many(db, batch, user_id)
        plain_by_id: dict[UUID, str | None] = {m.id: decrypted[i] for i, m in enumerate(msg_rows)}
        conv_title = decrypted[title_at] if title_at is not None else None
        if title_at is not None and conv_title is None:
            logger.warning("The title of conversation %s can no longer be read", conv.id)
        suggested_plain = decrypted[suggested_at] if suggested_at is not None else None
        save_as_plain = decrypted[save_as_at] if save_as_at is not None else None
        draft_out: ConversationDraftOut | None = None
        if draft_at is not None:
            if decrypted[draft_at] is None:
                logger.warning("The saved draft of conversation %s can no longer be read", conv.id)
            else:
                draft_out = ConversationDraftOut(
                    text=decrypted[draft_at], updated_at=draft_row.updated_at
                )
        msg_ids = [m.id for m in msg_rows]
        attachment_map: dict[UUID, list[MessageImageOut]] = {}
        file_map: dict[UUID, list[MessageFileOut]] = {}
        if msg_ids:
            att_rows = (
                (
                    await db.execute(
                        select(MessageAttachment).where(MessageAttachment.message_id.in_(msg_ids))
                    )
                )
                .scalars()
                .all()
            )
            to_decrypt: list[tuple[MessageAttachment, bytes]] = []
            for att in att_rows:
                # A sandbox output (a file an execution
                # environment delivered with a reply) and a sandbox-only
                # upload (a type the model cannot read) are listed by
                # metadata only: their bytes can be tens of MiB, and the
                # client fetches one through the download route. No blob is
                # read here.
                if att.origin == AttachmentOrigin.SANDBOX_OUTPUT or is_sandbox_only_media_type(
                    att.media_type
                ):
                    file_map.setdefault(att.message_id, []).append(
                        MessageFileOut(
                            id=att.id,
                            filename=att.filename,
                            media_type=att.media_type,
                            byte_size=att.byte_size,
                            origin=att.origin,
                        )
                    )
                    continue
                # Dual-read: which BlobStore backend
                # reads this attachment is decided by the ROW's own
                # storage_backend, never the process-wide BLOB_STORE
                # setting — see backend/storage/__init__.py's
                # get_blob_store_for_backend docstring for why. `postgres`
                # is handled directly against the row (PostgresBlobStore
                # has no independent key->bytes location — see
                # backend/storage/postgres.py); every other backend (today,
                # only `filesystem`) is a real object store addressed
                # purely by `object_key`, via the honest `BlobStore`
                # Protocol (no `row=` — correction).
                #
                # A MISSING blob file (a partial
                # restore, a BLOB_DATA_PATH mount that never came up, a
                # file the orphan sweep removed after a mismatched
                # restore — DEPLOYMENT.md's own restore-section warning)
                # used to raise `FileNotFoundError` straight out of this
                # loop with no guard, turning ONE missing attachment into
                # an unhandled 500 for the WHOLE conversation — every
                # message's text included, even though nothing is wrong
                # with the text. Before the filesystem backend this was structurally
                # impossible (the bytes lived in the same row/transaction
                # as the text); it is reachable now. Skip just the
                # unreadable attachment instead — the rest of the
                # conversation, and every other attachment on it, is
                # still returned.
                try:
                    backend = StorageBackend(att.storage_backend)
                    if backend == StorageBackend.POSTGRES:
                        # No BlobStore call at all — PostgresBlobStore has
                        # no location independent of this row (see
                        # backend/storage/postgres.py); `att.data` IS the
                        # ciphertext. The migration's own CHECK constraint
                        # guarantees this is non-NULL for a `postgres` row.
                        ciphertext = att.data
                    else:
                        # `to_thread`:
                        # `store.get()` is a real, synchronous file read
                        # for `filesystem` — off the event loop, or every
                        # other in-flight request on this process stalls
                        # for the duration of this one attachment's disk
                        # I/O.
                        ciphertext = await asyncio.to_thread(
                            get_blob_store_for_backend(backend).get, att.object_key or ""
                        )
                except Exception:  # a missing blob file (and any other read failure)
                    logger.warning(
                        "Attachment read failed (attachment_id=%s object_key=%s) — "
                        "skipping it; the rest of the conversation is still returned.",
                        att.id,
                        att.object_key,
                        exc_info=True,
                    )
                    continue
                to_decrypt.append((att, ciphertext))
            # Every attachment decrypted in one batch (one statement
            # when all are readable); one that cannot be is skipped like a missing file.
            raws = await try_decrypt_many(db, [ct for _a, ct in to_decrypt], user_id, binary=True)
            for (att, _ct), raw in zip(to_decrypt, raws, strict=True):
                if raw is None:
                    logger.warning(
                        "Attachment %s cannot be decrypted — skipping it; the rest of the "
                        "conversation is still returned.",
                        att.id,
                    )
                    continue
                attachment_map.setdefault(att.message_id, []).append(
                    MessageImageOut(
                        data=base64.b64encode(raw).decode(),
                        media_type=att.media_type,
                        filename=att.filename,
                        id=att.id,
                    )
                )

        # The latest user message carries the server's own retry
        # decision — the rule `retry_of` is enforced by — so a reloaded
        # client never guesses it.
        latest_user = next((m for m in reversed(msg_rows) if m.role == "user"), None)
        latest_retry: MessageRetryOut | None = None
        # No ↻ Retry on a prompt that cannot be read (it would be
        # refused anyway).
        if latest_user is not None and plain_by_id.get(latest_user.id) is not None:
            eligibility = await retry_eligibility(db, conv.id, latest_user)
            latest_retry = MessageRetryOut(
                allowed=eligibility.allowed,
                running=eligibility.may_be_running,
                wrote_tools=eligibility.wrote_tools,
                skill_id=eligibility.skill_id,
                heartbeat_age_ms=eligibility.heartbeat_age_ms,
                can_continue=eligibility.can_resume,
                turn_status=latest_user.turn_status,
                last_error_code=eligibility.last_error_code,
                # Only a stopped prompt can carry it: a clean reload reads nothing more.
                workspace_daemons_restarted=eligibility.last_error_code == "stopped"
                and await latest_attempt_restarted_daemons(db, conv.id, latest_user),
            )

        # The failed automation run a delivery thread's last
        # message belongs to offers ↻ Retry / Continue there.
        run_retry_by_message: dict[UUID, MessageRunRetryOut] = {}
        last_of_run: dict[UUID, Message] = {
            m.automation_run_id: m for m in msg_rows if m.automation_run_id is not None
        }
        if last_of_run:
            for run_id, (automation_id, offered) in (
                await actions_for_thread_runs(db, user_id, conv.id, list(last_of_run))
            ).items():
                run_retry_by_message[last_of_run[run_id].id] = MessageRunRetryOut(
                    automation_id=automation_id,
                    run_id=run_id,
                    can_retry=offered.can_retry,
                    can_continue=offered.can_continue,
                    wrote=offered.wrote,
                    wrote_tools=offered.wrote_tools,
                )

        # One statement, and none at all unless a message is a copy that carries a persona.
        copied_persona_ids = {m.copied_persona_id for m in msg_rows if m.copied_persona_id}
        copied_personas = (
            {
                r.id: MessagePersonaOut(id=r.id, name=r.name, icon_url=r.icon_url)
                for r in (
                    await db.execute(
                        select(Persona.id, Persona.name, Persona.icon_url).where(
                            Persona.id.in_(copied_persona_ids)
                        )
                    )
                ).all()
            }
            if copied_persona_ids
            else {}
        )
        check_by_message = await answer_checks.read_states(
            db,
            user_id=user_id,
            rows=list(msg_rows),
            plain_by_id=plain_by_id,
            visibility=visibility,
        )
        messages = []
        unreadable: list[tuple[UUID, int]] = []
        for m in msg_rows:
            content = plain_by_id[m.id]
            if content is None:
                unreadable.append((m.id, m.sequence))
            suggested = suggested_plain if m is last_msg else None
            # The reveal box of the answer (ids and labels, never values).
            secrets, secrets_unavailable = await message_secrets.read_public(db, m, user_id)
            if m is last_msg and suggested_at is not None and suggested is None:
                unreadable.append((m.id, m.sequence))
            messages.append(
                MessageOut(
                    id=m.id,
                    sequence=m.sequence,
                    role=m.role,
                    content=content if content is not None else "",
                    unreadable=content is None,
                    created_at=m.created_at,
                    trace_events=trace_map.get(m.audit_event_id, []) if m.audit_event_id else [],
                    persona=copied_personas.get(m.copied_persona_id)
                    if m.copied_persona_id
                    else None,
                    is_error=(m.audit_event_id in error_audit_ids if m.audit_event_id else False)
                    or m.copied_answer_status == CopiedAnswerStatus.ERROR,
                    is_clarification=(
                        m.audit_event_id in clarification_audit_ids if m.audit_event_id else False
                    )
                    or m.copied_answer_status == CopiedAnswerStatus.CLARIFICATION,
                    images=attachment_map.get(m.id, []),
                    files=file_map.get(m.id, []),
                    automation_run_id=m.automation_run_id,
                    retry=latest_retry if m is latest_user else None,
                    run_retry=run_retry_by_message.get(m.id),
                    cut_off=bool(m.cut_off),
                    cut_off_reason=m.cut_off_reason if m.cut_off else None,
                    chain_step=m.chain_step if m.role == "assistant" else None,
                    tool_results_compacted=bool(m.tool_results_compacted),
                    answer_check=check_by_message.get(m.id),
                    summary_note=(
                        conv.rolling_summary is not None
                        and conv.summary_marker_sequence is not None
                        and m.sequence == conv.summary_marker_sequence
                    ),
                    usage=(
                        usage_by_audit.get(m.audit_event_id)
                        if m.role == "assistant" and m.audit_event_id
                        else None
                    ),
                    user_choices=await read_user_choices(db, m.user_choices, user_id),
                    secrets=secrets,
                    secrets_unavailable=secrets_unavailable,
                    suggested_prompt=suggested,
                    save_as_suggestion=parse_save_as(save_as_plain) if m is last_msg else None,
                )
            )
        if unreadable:
            logger.warning(
                "Conversation %s: %d stored value(s) cannot be read on reload "
                "(message ids %s, sequences %s)",
                conv.id,
                len(unreadable),
                [str(i) for i, _ in unreadable],
                [n for _, n in unreadable],
            )

        branched_from_automation_name = None
        if conv.branched_from_automation_id is not None:
            # The name the owner sees (their own, else the blueprint's).
            named = (
                await db.execute(
                    select(Automation, AutomationInstance)
                    .outerjoin(
                        AutomationInstance,
                        and_(
                            AutomationInstance.blueprint_id == Automation.id,
                            AutomationInstance.user_id == user_id,
                        ),
                    )
                    .where(Automation.id == conv.branched_from_automation_id)
                )
            ).first()
            branched_from_automation_name = (
                effective_name(named[0], named[1]) if named is not None else None
            )

        branched_from_conversation_title = None
        if conv.branched_from_conversation_id is not None:
            source_title = (
                await db.execute(
                    select(Conversation.title).where(
                        Conversation.id == conv.branched_from_conversation_id,
                        Conversation.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if source_title is not None:
                branched_from_conversation_title = await try_decrypt_message_content(
                    db, source_title, user_id
                )

        personas_map = await personas_by_conversation(db, user_id, [conv.id])

        return ConversationDetail(
            id=conv.id,
            created_at=conv.created_at,
            last_message_at=conv.last_message_at,
            message_count=conv.message_count,
            title=conv_title,
            branched_from_automation_id=conv.branched_from_automation_id,
            branched_from_automation_name=branched_from_automation_name,
            branched_from_conversation_id=conv.branched_from_conversation_id,
            branched_from_conversation_title=branched_from_conversation_title,
            personas=personas_map.get(conv.id, []),
            is_monitoring=await is_monitoring_conversation(db, conv.id),
            messages=messages,
            draft=draft_out,
            summary_updated_at=conv.summary_updated_at
            if conv.rolling_summary is not None
            else None,
            accepts_sandbox_files=any(
                p.available and p.attaches_file_tools for p in personas_map.get(conv.id, [])
            ),
        )


async def get_conversation_summary(
    user_id: UUID, conversation_id: UUID
) -> ConversationSummaryTextOut:
    """The caller's conversation's rolling summary text ("Show
    summary"). ``NotFoundError`` for someone else's conversation, and for one
    that has no summary."""
    async with session() as db:
        await _owned_or_404(db, conversation_id, user_id)
        found = await read_summary_text(
            db,
            conversation_id,
            user_id,
            boundary_sequence=await _latest_run_boundary_sequence(db, conversation_id),
        )
        if found is None:
            raise NotFoundError("This conversation has no summary")
        return ConversationSummaryTextOut(text=found[0], updated_at=found[1])


# The conversation's usage - an aggregate over its audit rows, by
# the (conversation_id, timestamp) index of migration 0167. A row written
# since the cost snapshot (migration 0169) is read from ``cost_details`` (one
# entry per counted call, the title already left out); a row from before it
# has only ``token_usage``, so its calls are counted for tokens and make the
# cost partial. Both statements are static text with bound parameters.
_SNAPSHOT_USAGE_SQL = sql_text(
    """
    SELECT d.value->>'model_id' AS model_id,
           max(d.value->>'model') AS model,
           count(*) AS calls,
           COALESCE(sum((d.value->>'input_tokens')::bigint), 0) AS input_tokens,
           COALESCE(sum((d.value->>'output_tokens')::bigint), 0) AS output_tokens,
           sum((d.value->>'cost')::numeric) AS cost_usd,
           bool_or(d.value->>'partial_reason' IS NOT NULL) AS cost_partial,
           bool_or(d.value->>'partial_reason' = 'unmeasured'
                   OR COALESCE((d.value->>'unmeasured_requests')::int, 0) > 0) AS tokens_partial
    FROM audit_tool_calls a
    CROSS JOIN LATERAL jsonb_array_elements(a.cost_details) AS d(value)
    WHERE a.conversation_id = :conversation_id
      AND a.user_id = :user_id
      AND jsonb_typeof(a.cost_details) = 'array'
    GROUP BY d.value->>'model_id'
    """
)
_LEGACY_USAGE_SQL = sql_text(
    """
    SELECT count(*) AS calls,
           COALESCE(sum((c.value->>'input_tokens')::bigint), 0) AS input_tokens,
           COALESCE(sum((c.value->>'output_tokens')::bigint), 0) AS output_tokens,
           COALESCE(bool_or(COALESCE((c.value->>'unmeasured_requests')::int, 0) > 0), false)
               AS tokens_partial
    FROM audit_tool_calls a
    CROSS JOIN LATERAL jsonb_array_elements(a.token_usage->'calls') AS c(value)
    WHERE a.conversation_id = :conversation_id
      AND a.user_id = :user_id
      AND COALESCE(jsonb_typeof(a.cost_details), 'null') <> 'array'
      AND jsonb_typeof(a.token_usage) = 'object'
      AND jsonb_typeof(a.token_usage->'calls') = 'array'
      AND COALESCE(c.value->>'agent_purpose', '') NOT IN :excluded
    """
).bindparams(bindparam("excluded", expanding=True))


async def get_conversation_usage(
    user_id: UUID, conversation_id: UUID, visibility: UsageBoxes
) -> ConversationUsageOut:
    """The conversation's total tokens and estimated cost, and its breakdown by
    model - what the conversation's "Usage" entry shows.

    Owner-scoped like every read here (``NotFoundError`` for someone else's
    conversation, and only the owner's own audit rows count) and subject to the
    same visibility rule as the per-answer usage: a *visibility* with neither Tokens
    nor Cost is the caller's to refuse before getting here; token fields
    need Tokens and cost fields need Cost."""
    with_cost = visibility.cost
    with_tokens = visibility.tokens
    async with session() as db:
        conv = await _owned_or_404(db, conversation_id, user_id)
        params = {"conversation_id": conv.id, "user_id": user_id}
        snapshot_rows = (await db.execute(_SNAPSHOT_USAGE_SQL, params)).mappings().all()
        legacy = (
            (
                await db.execute(
                    _LEGACY_USAGE_SQL, {**params, "excluded": sorted(USAGE_EXCLUDED_AGENT_PURPOSES)}
                )
            )
            .mappings()
            .one()
        )

    models: list[ConversationUsageModelOut] = []
    total_in = total_out = 0
    total_cost = Decimal(0)
    cost_partial = False
    tokens_partial = False
    for r in sorted(snapshot_rows, key=lambda r: -(r["input_tokens"] + r["output_tokens"])):
        total_in += r["input_tokens"]
        total_out += r["output_tokens"]
        total_cost += r["cost_usd"] or Decimal(0)
        cost_partial = cost_partial or bool(r["cost_partial"])
        tokens_partial = tokens_partial or bool(r["tokens_partial"])
        models.append(
            ConversationUsageModelOut(
                model_id=r["model_id"],
                model=r["model"],
                calls=r["calls"],
                input_tokens=r["input_tokens"] if with_tokens else None,
                output_tokens=r["output_tokens"] if with_tokens else None,
                cost_usd=format(r["cost_usd"], "f")
                if with_cost and r["cost_usd"] is not None
                else None,
                cost_partial=bool(r["cost_partial"]) if with_cost else None,
            )
        )
    has_legacy = legacy["calls"] > 0
    if has_legacy:
        total_in += legacy["input_tokens"]
        total_out += legacy["output_tokens"]
        tokens_partial = tokens_partial or bool(legacy["tokens_partial"])
        cost_partial = True
        models.append(
            ConversationUsageModelOut(
                calls=legacy["calls"],
                input_tokens=legacy["input_tokens"] if with_tokens else None,
                output_tokens=legacy["output_tokens"] if with_tokens else None,
                cost_usd=None,
                cost_partial=True if with_cost else None,
            )
        )
    out = ConversationUsageOut(
        input_tokens=total_in if with_tokens else None,
        output_tokens=total_out if with_tokens else None,
        total_tokens=total_in + total_out if with_tokens else None,
        tokens_partial=tokens_partial if with_tokens else False,
        models=models,
    )
    if with_cost:
        out.cost_usd = None if has_legacy and not snapshot_rows else format(total_cost, "f")
        out.cost_partial = cost_partial
    return out


async def update_conversation(
    user_id: UUID,
    conversation_id: UUID,
    *,
    pinned: bool | None = None,
    title: str | None = None,
) -> ConversationSummary:
    """Pin and/or rename a conversation the caller owns.

    A rename stores the (already trimmed) title encrypted like a generated one
    and sets ``title_user_set`` — a manual name always wins over auto-title."""
    async with session() as db:
        conv = await _owned_or_404(db, conversation_id, user_id)
        if pinned is not None:
            conv.pinned = pinned
        if title is not None:
            conv.title = await encrypt_message_content(db, title, user_id)
            conv.title_user_set = True
        await db.commit()
        await db.refresh(conv)
        activities = with_runner(user_id, await activities_for(db, user_id, [conv.id]))
        if title is not None:
            # The owner's other tabs rename it live.
            from backend.turns import get_turn_runner
            from backend.turns.frames import renamed_frame

            get_turn_runner().publish_user(user_id, renamed_frame(conv.id, title))
        return ConversationSummary(
            activity=activities.get(conv.id),
            id=conv.id,
            created_at=conv.created_at,
            last_message_at=conv.last_message_at,
            message_count=conv.message_count,
            title=await _decrypt_title(db, conv, user_id),
            pinned=conv.pinned,
        )


async def repick_conversation_personas(
    user_id: UUID, conversation_id: UUID, persona_ids: list[UUID]
) -> ConversationPersonasResult:
    """Give a conversation with no reachable persona a new selection — the escape hatch for the two
    refused states (a
    conversation that never had a selection, e.g. a delivery thread no
    connected persona offers, and one whose every persona dropped out).

    * Someone else's (or no) conversation -> ``NotFoundError`` (404).
    * An automation's MONITORING conversation (the run record the engine
      appends every run to) -> ``ConflictError`` (409,
      ``monitoring_conversation``), checked first: it stays read only
      (decision 2026-09-29).
    * The conversation still has a persona the caller can reach
      (``selection_state`` is ``live``) -> ``ConflictError`` (409,
      ``selection_fixed``): an existing conversation's selection stays
      fixed; the re-pick reopens only a conversation that cannot take a
      turn.
    * Any id not among the caller's connected, enabled personas (the same
      rule as starting a conversation, ``resolve_validated_persona_selection``)
      -> ``ValidationError`` (422); nothing is written.

    On success the old ``conversation_personas`` rows are replaced by the
    new ones, in the order given, in one transaction; messages and their
    trace events are untouched. The conversation row is locked for the
    duration so two concurrent re-picks cannot both pass the state check.
    Returns the new chips (the shape ``ConversationDetail.personas``
    carries) and the conversation's turn-allowed flag.
    """
    async with session() as db:
        conv = (
            await db.execute(
                select(Conversation).where(Conversation.id == conversation_id).with_for_update()
            )
        ).scalar_one_or_none()
        if conv is None or conv.user_id != user_id:
            raise NotFoundError("Conversation not found")
        if await is_monitoring_conversation(db, conv.id):
            raise ConflictError(PERSONA_REPICK_MONITORING_DETAIL)
        if await selection_state(db, user_id, conv.id) == "live":
            raise ConflictError(PERSONA_SELECTION_FIXED_DETAIL)
        personas = await resolve_validated_persona_selection(db, user_id, persona_ids)
        if not personas:
            raise ValidationError(PERSONA_SELECTION_UNAVAILABLE_DETAIL)
        await replace_conversation_personas(db, conv.id, personas)
        chips = (await personas_by_conversation(db, user_id, [conv.id])).get(conv.id, [])
        return ConversationPersonasResult(
            personas=chips, turn_allowed=any(c.available for c in chips)
        )


async def delete_conversation(user_id: UUID, conversation_id: UUID) -> None:
    async with session() as db:
        conv = await _owned_or_404(db, conversation_id, user_id)
        # Collect refs BEFORE the
        # row (and its messages/attachments cascade) is removed, delete
        # the blobs only AFTER that removal has committed — see
        # `delete_attachment_blobs`'s own docstring for why the ordering
        # matters.
        refs = await collect_attachment_blob_refs(db, [conv.id])
        # Its environment sessions cascade away with it;
        # their sandboxes are deleted after the commit, outside the session.
        sandboxes = await environment_sessions.live_sandboxes_for_conversations(db, [conv.id])
        await db.delete(conv)
        await db.commit()
        await asyncio.to_thread(delete_attachment_blobs, refs)
    await environment_sessions.remove_sandboxes(
        sandboxes, EnvironmentSessionEndReason.CONVERSATION_DELETED
    )
    _announce_deleted(user_id, [conversation_id])


def _announce_deleted(user_id: UUID, conversation_ids: list[UUID]) -> None:
    """The owner's other tabs drop the conversations from
    their sidebars (user channel; ids only)."""
    from backend.turns import get_turn_runner
    from backend.turns.frames import deleted_frame

    runner = get_turn_runner()
    for conversation_id in conversation_ids:
        runner.publish_user(user_id, deleted_frame(conversation_id))


async def delete_all_conversations(user_id: UUID) -> int:
    """Delete every conversation this user owns; returns how many.

    The ids are fetched before the delete both to report the count (the
    bulk DELETE's rowcount is not the number the caller is told about —
    messages and attachments cascade, not this table alone) and to collect attachment blob refs
    BEFORE the row cascade removes them — the actual best-effort
    ``BlobStore.delete`` calls happen only AFTER that cascade has
    committed.
    """
    async with session() as db:
        conv_ids = (
            (await db.execute(select(Conversation.id).where(Conversation.user_id == user_id)))
            .scalars()
            .all()
        )
        count = len(conv_ids)
        refs = await collect_attachment_blob_refs(db, conv_ids)
        # As in `delete_conversation`.
        sandboxes = await environment_sessions.live_sandboxes_for_conversations(db, conv_ids)
        await db.execute(Conversation.__table__.delete().where(Conversation.user_id == user_id))
        await db.commit()
        await asyncio.to_thread(delete_attachment_blobs, refs)
    await environment_sessions.remove_sandboxes(
        sandboxes, EnvironmentSessionEndReason.CONVERSATION_DELETED
    )
    _announce_deleted(user_id, list(conv_ids))
    return count


async def delete_conversations_by_id(
    user_id: UUID, conversation_ids: list[UUID], *, keep_pinned_and_run_logs: bool = False
) -> list[UUID]:
    """Delete the given conversations that *user_id* owns (anything else in
    *conversation_ids* is ignored, never an error); returns the ids removed.
    The cleanup is ``delete_all_conversations``'s: blob refs collected before
    the cascade and deleted after the commit, sandboxes removed after it
    (the sidebar's group delete).

    With *keep_pinned_and_run_logs* the rows are selected ``FOR UPDATE`` under
    the same predicate (not pinned, not an automation instance's monitoring
    conversation) and deleted in that transaction, so a conversation pinned
    after the caller computed its list is kept, not just filtered out earlier."""
    if not conversation_ids:
        return []
    keep = []
    if keep_pinned_and_run_logs:
        run_log = (
            select(AutomationInstance.id)
            .where(AutomationInstance.conversation_id == Conversation.id)
            .exists()
        )
        keep = [Conversation.pinned.is_(False), ~run_log]
    async with session() as db:
        owned = list(
            (
                await db.execute(
                    select(Conversation.id)
                    .where(
                        Conversation.user_id == user_id,
                        Conversation.id.in_(conversation_ids),
                        *keep,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not owned:
            return []
        refs = await collect_attachment_blob_refs(db, owned)
        sandboxes = await environment_sessions.live_sandboxes_for_conversations(db, owned)
        await db.execute(
            Conversation.__table__.delete().where(
                Conversation.user_id == user_id, Conversation.id.in_(owned), *keep
            )
        )
        await db.commit()
        await asyncio.to_thread(delete_attachment_blobs, refs)
    await environment_sessions.remove_sandboxes(
        sandboxes, EnvironmentSessionEndReason.CONVERSATION_DELETED
    )
    _announce_deleted(user_id, owned)
    return owned


async def admin_user_conversations_summary(user_id: UUID) -> AdminUserConversationsSummary:
    """Aggregate conversation metadata for one user, for the admin surface.

    **METADATA ONLY — this is an invariant, not an implementation detail.**
    Admins cannot read message content: nothing here selects ``messages`` (or
    any encrypted column), and no decryption helper is called with — or could
    succeed for — another user's id. Only counts and timestamps off the
    ``conversations`` table leave this function. Keep it that way.
    """
    async with session() as db:
        row = (
            await db.execute(
                select(
                    func.count(Conversation.id).label("total_conversations"),
                    func.coalesce(func.sum(Conversation.message_count), 0).label("total_messages"),
                    func.min(Conversation.created_at).label("oldest_at"),
                    func.max(Conversation.last_message_at).label("newest_at"),
                ).where(Conversation.user_id == user_id)
            )
        ).one()
        return AdminUserConversationsSummary(
            total_conversations=row.total_conversations,
            total_messages=row.total_messages,
            oldest_at=row.oldest_at,
            newest_at=row.newest_at,
        )


async def branch_from_run(
    user_id: UUID, *, source_conversation_id: UUID, automation_run_id: UUID
) -> tuple[UUID, str]:
    """Copy one automation run's messages into a new ordinary conversation.

    Ownership of the SOURCE is enforced first, so a caller who does not own it
    gets the same not-found as every other route rather than learning that the
    id exists. Raises ``NotFoundError`` for an unknown run as well — the run is
    only meaningful within a conversation the caller owns.
    """
    async with session() as db:
        source = await load_conversation_owned_by(db, source_conversation_id, user_id)
        if source is None:
            raise NotFoundError("Conversation not found")

        named = (
            await db.execute(
                select(Automation, AutomationInstance)
                .join(AutomationInstance, AutomationInstance.blueprint_id == Automation.id)
                .where(AutomationInstance.conversation_id == source.id)
            )
        ).first()
        title = (
            f"Branched: {effective_name(named[0], named[1])}" if named else "Branched conversation"
        )

        new_conv = await branch_conversation_from_run(
            db,
            source_conversation_id=source.id,
            automation_run_id=automation_run_id,
            user_id=user_id,
            title=title,
            branched_from_automation_id=named[0].id if named else None,
        )
        if new_conv is None:
            raise NotFoundError("Unknown automation run")
        return new_conv.id, title


# What "Branch" under an answer refuses, as the ``code`` of a 409.
BRANCH_NOT_AN_ANSWER = "not_an_answer"
BRANCH_ANSWER_FAILED = "answer_failed"
BRANCH_ANSWER_NOT_FINISHED = "answer_not_finished"
BRANCH_TITLE_SUFFIX = " (branch)"
BRANCH_UNTITLED = "Conversation"


def _branch_refusal(code: str, message: str) -> ConflictError:
    return ConflictError(message, detail={"code": code, "message": message})


async def branch_from_answer(
    user_id: UUID, *, conversation_id: UUID, message_id: UUID
) -> tuple[UUID, str]:
    """Fork the caller's conversation at an answer: a new conversation with every
    message up to and including *message_id*, which the caller continues; the
    original is untouched (``branch_conversation_from_answer`` says what is copied).

    Ownership comes first, so someone else's conversation and an unknown message
    are the same ``NotFoundError`` as everywhere (nothing tells them apart).
    Refused with a ``ConflictError`` whose ``detail['code']`` is
    ``not_an_answer`` (a prompt, or a clarifying question), ``answer_failed``
    (an error reply) or ``answer_not_finished`` (its prompt's turn is queued,
    running or paused).
    """
    async with session() as db:
        source = await load_conversation_owned_by(db, conversation_id, user_id)
        if source is None:
            raise NotFoundError("Conversation not found")
        answer = (
            await db.execute(
                select(Message).where(
                    Message.id == message_id, Message.conversation_id == source.id
                )
            )
        ).scalar_one_or_none()
        if answer is None:
            raise NotFoundError("Message not found")
        if answer.role != "assistant":
            raise _branch_refusal(BRANCH_NOT_AN_ANSWER, "Only an answer can be branched.")
        if answer.copied_answer_status == CopiedAnswerStatus.ERROR:
            raise _branch_refusal(BRANCH_ANSWER_FAILED, "A failed answer cannot be branched.")
        if answer.copied_answer_status == CopiedAnswerStatus.CLARIFICATION:
            raise _branch_refusal(BRANCH_NOT_AN_ANSWER, "A clarifying question cannot be branched.")
        if answer.audit_event_id is not None:
            status = (
                await db.execute(
                    select(AuditEvent.status).where(AuditEvent.id == answer.audit_event_id)
                )
            ).scalar_one_or_none()
            if status in (AuditStatus.ERROR, AuditStatus.RBAC_DENIED):
                raise _branch_refusal(BRANCH_ANSWER_FAILED, "A failed answer cannot be branched.")
            if status == AuditStatus.CLARIFICATION_REQUESTED:
                raise _branch_refusal(
                    BRANCH_NOT_AN_ANSWER, "A clarifying question cannot be branched."
                )
        prompt_status = (
            await db.execute(
                select(Message.turn_status)
                .where(
                    Message.conversation_id == source.id,
                    Message.role == "user",
                    Message.sequence < answer.sequence,
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if prompt_status in (TurnStatus.QUEUED, TurnStatus.RUNNING, TurnStatus.PAUSED):
            raise _branch_refusal(BRANCH_ANSWER_NOT_FINISHED, "This answer is not finished yet.")

        original = (
            await try_decrypt_message_content(db, source.title, user_id)
            if source.title is not None
            else None
        ) or BRANCH_UNTITLED
        keep = MAX_CONVERSATION_TITLE_LENGTH - len(BRANCH_TITLE_SUFFIX)
        # A branch of a branch keeps one suffix.
        title = (
            original
            if original.endswith(BRANCH_TITLE_SUFFIX)
            else original[:keep].rstrip() + BRANCH_TITLE_SUFFIX
        )

        new_conv = await branch_conversation_from_answer(
            db, source=source, answer=answer, user_id=user_id, title=title
        )
        logger.info(
            "Conversation %s branched into %s at message %s", source.id, new_conv.id, answer.id
        )
        return new_conv.id, title


@dataclass(frozen=True)
class AttachmentDownload:
    """One stored attachment, decrypted, for the download route."""

    media_type: str
    filename: str | None
    data: bytes


async def read_attachment_for_download(
    user_id: UUID, conversation_id: UUID, attachment_id: UUID
) -> AttachmentDownload:
    """The decrypted bytes of an attachment of *conversation_id*. Owner only: a conversation or an
    attachment that is not the
    caller's, or does not exist, or whose blob can no longer be read, is the
    same ``NotFoundError`` — nothing tells them apart."""
    async with session() as db:
        att = (
            await db.execute(
                select(MessageAttachment)
                .join(Message, Message.id == MessageAttachment.message_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    MessageAttachment.id == attachment_id,
                    Message.conversation_id == conversation_id,
                    Conversation.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if att is None:
            raise NotFoundError("Attachment not found")
        try:
            data = await read_attachment_plaintext(db, att, user_id)
        except (FileNotFoundError, OSError) as exc:
            logger.warning("Attachment read failed (attachment_id=%s)", attachment_id)
            raise NotFoundError("Attachment not found") from exc
        return AttachmentDownload(media_type=att.media_type, filename=att.filename, data=data)
