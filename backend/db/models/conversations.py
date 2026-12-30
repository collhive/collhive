import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.db.base import Base
from backend.db.constants import (
    NOW,
    AttachmentOrigin,
    CopiedAnswerStatus,
    CutOffReason,
    StorageBackend,
    TurnStatus,
    TurnWaitReason,
    sql_in,
)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        sa.CheckConstraint(
            "(rolling_summary IS NULL) = (summary_through_sequence IS NULL)",
            name="ck_conversations_summary_pair",
        ),
        # Migration 0212: a conversation delete SET NULLs this self-FK.
        sa.Index(
            "ix_conversations_branched_from_conversation_id",
            "branched_from_conversation_id",
            postgresql_where=sa.text("branched_from_conversation_id IS NOT NULL"),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    last_message_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    message_count = sa.Column(sa.Integer, nullable=False, default=0)
    pending_clarification = sa.Column(JSONB, nullable=True)
    title = sa.Column(sa.LargeBinary, nullable=True)
    # The employee renamed the conversation. A manual name always
    # wins: auto-title never runs for it, and its conditional write skips it.
    title_user_set = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    pinned = sa.Column(sa.Boolean, nullable=False, default=False, server_default=sa.text("false"))
    # Migration 0156: the latest assistant reply the owner
    # has seen. The sidebar dot of an ended turn is lit while the latest reply
    # is not this id; a Continue that appends to a reply clears it (the reply is
    # new again). A marker, not a relation: no foreign key. Existing
    # conversations were backfilled as seen.
    last_seen_message_id = sa.Column(UUID(as_uuid=True), nullable=True)
    # Migration 0172: the rolling summary of the messages a model
    # call could not carry - encrypted with the owner's key like a message -
    # and its cursor, the last message sequence it covers (moved only by a
    # compare-and-set). Both NULL until the first summary; the pair CHECK keeps
    # them together. `summary_marker_sequence` is the prompt of the turn that
    # first summarised: where the thread shows its "summarised" line (set once).
    rolling_summary = sa.Column(sa.LargeBinary, nullable=True)
    summary_through_sequence = sa.Column(sa.Integer, nullable=True)
    summary_marker_sequence = sa.Column(sa.Integer, nullable=True)
    summary_updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # Set when this conversation was created by branching a single run out of
    # an automation's own conversation — used only for a
    # "branched from <automation display_name>" breadcrumb. ON DELETE SET
    # NULL: deleting the source automation must not affect this conversation,
    # which is otherwise fully ordinary (no automation_id, no
    # automation_run_id on its messages, normal RBAC, no read-only ceiling).
    branched_from_automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Migration 0212: set when this conversation was created by "Branch" under an
    # answer of another conversation; read only for the "Branched from <title>"
    # breadcrumb (the source's CURRENT title). ON DELETE SET NULL: deleting the
    # source leaves this conversation whole and drops the breadcrumb.
    branched_from_conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )

    # NOTE: a `personas` viewonly relationship onto the
    # conversation_personas join used to live here. Removed — nothing read
    # it. The real readers (`backend/services/_supervisor.py::live_selection`
    # and `backend/services/_conversations_personas.py::personas_by_conversation`)
    # each need a shape a bare relationship access can't produce anyway —
    # the former the still-reachable personas in selection order, the
    # latter the `available`-flagged chip — so both query
    # `ConversationPersona` directly rather than through this class.


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        sa.CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role"),
        sa.CheckConstraint(
            f"cut_off_reason IS NULL OR {sql_in('cut_off_reason', CutOffReason)}",
            name="ck_messages_cut_off_reason",
        ),
        sa.CheckConstraint(
            f"turn_status IS NULL OR {sql_in('turn_status', TurnStatus)}",
            name="ck_messages_turn_status",
        ),
        sa.CheckConstraint(
            f"turn_wait_reason IS NULL OR {sql_in('turn_wait_reason', TurnWaitReason)}",
            name="ck_messages_turn_wait_reason",
        ),
        sa.UniqueConstraint("conversation_id", "sequence", name="uq_messages_conv_seq"),
        # Migration 0212: a persona delete SET NULLs copied_persona_id.
        sa.Index(
            "ix_messages_copied_persona_id",
            "copied_persona_id",
            postgresql_where=sa.text("copied_persona_id IS NOT NULL"),
        ),
        sa.CheckConstraint("chain_step IS NULL OR chain_step >= 1", name="ck_messages_chain_step"),
        sa.CheckConstraint(
            f"copied_answer_status IS NULL OR {sql_in('copied_answer_status', CopiedAnswerStatus)}",
            name="ck_messages_copied_answer_status",
        ),
        # Migration 0158: what a runner's claim and the
        # dead-turn sweep scan - only the few queued/running prompts.
        sa.Index(
            "ix_messages_turn_queue",
            "turn_queued_at",
            postgresql_where=sa.text("turn_status = 'queued'"),
        ),
        sa.Index(
            "ix_messages_turn_active",
            "heartbeat_at",
            postgresql_where=sa.text("turn_status IN ('queued', 'running')"),
        ),
        # Migration 0162: the paused turns the platform-activity
        # view lists.
        sa.Index(
            "ix_messages_turn_paused",
            "created_at",
            postgresql_where=sa.text("turn_status = 'paused'"),
        ),
        # Migration 0195: the housekeeping pass drops the few secret
        # blobs past their day.
        sa.Index(
            "ix_messages_secret_items_expiry",
            "secret_items_expires_at",
            postgresql_where=sa.text("secret_items IS NOT NULL"),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sequence = sa.Column(sa.Integer, nullable=False)
    role = sa.Column(sa.Text, nullable=False)
    content = sa.Column(sa.LargeBinary, nullable=False)  # encrypted bytes
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    audit_event_id = sa.Column(UUID(as_uuid=True), nullable=True, index=True)
    # Set on both messages (prompt + result) of an automation run.
    # A real FK to automation_runs.id (migration 0092) —
    # before that it was a bare, un-FK'd per-run grouping token minted by the
    # automation runner (there was no automation_runs table to reference).
    # ON DELETE SET NULL: a run being deleted (the instance/blueprint it
    # belongs to cascades onto it) must not delete chat history — the
    # message survives, just loses its run-divider/history-boundary
    # grouping. Lets the frontend group messages under a run divider and
    # lets the backend find "where does history start" without joining
    # audit_tool_calls per turn.
    automation_run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Migration 0133: a running chat turn's heartbeat, stamped
    # on its prompt (this user message) by `backend.services.turn_heartbeat`
    # while the turn runs. `retry_eligibility` refuses ↻ Retry while it is
    # fresh. NULL: a prompt stored, judged by the old age rule.
    heartbeat_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # The attempt holding the claim has ended
    # (`backend.services.turn_heartbeat.end_turn_attempt`) — the turn's own
    # end, or a refusal after its claim. Liveness is "fresh and not ended";
    # a new claim clears it.
    heartbeat_ended = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    # The token of the claim the heartbeat
    # belongs to (fresh per claim). Beats and the end write are guarded by
    # it, so an older attempt never refreshes or ends a newer claim.
    heartbeat_claim = sa.Column(UUID(as_uuid=True), nullable=True)
    # Migration 0146: the next-prompt suggestion the answer's turn
    # made (``suggest_next_prompt``), encrypted with the user's DEK like
    # ``content``. Only an assistant message carries one; it is offered again on
    # reload while that message is the conversation's latest.
    suggested_prompt = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0196: the "Save as a skill" / "Automate this" chip the
    # answer's turn offered (``suggest_save_as``): ``{kind, request}`` as JSON, encrypted
    # with the user's DEK like ``content``. Shown again on reload while this message is the
    # conversation's latest; the employee's x clears it.
    save_as_suggestion = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0151: this assistant message's text ended on the
    # model's output limit (`finish_reason == 'length'`) and was kept as the
    # answer. Continue appends to it and clears the flag once the
    # continuation ends normally; ↻ Retry of the prompt treats it as
    # unanswered (`retry_eligibility`).
    cut_off = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    # Why it was cut off (`CutOffReason`): `length` (Continue offered) or
    # `context_window` (the conversation filled the model's context — Retry
    # only). NULL exactly when `cut_off` is false.
    cut_off_reason = sa.Column(sa.Text, nullable=True)
    # Migration 0173: the run that wrote this assistant message
    # replaced some earlier tool results with stubs to make room (the quiet line
    # "Some earlier tool results were compacted to make room." under the answer).
    # Set when the turn ends - never derived from trace rows.
    tool_results_compacted = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    # Migration 0152: the tool calls (and the results the model
    # was sent) of the failed attempt whose error reply this is, encrypted with
    # the user's DEK like ``content`` — JSON, see ``backend.agents.resume``.
    # Only an assistant error reply of a turn that failed with a retryable code
    # after at least one tool call carries one. A ``resume_of`` turn replays
    # it; it is cleared when a later attempt of the prompt is answered.
    resume_state = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0153: a chat turn's explicit state, on its PROMPT
    # (a user message): queued | running | paused | ended (`TurnStatus`). The
    # heartbeat still proves a `running` turn is alive. NULL on an
    # assistant message and on a prompt stored.
    turn_status = sa.Column(sa.Text, nullable=True)
    # Migration 0153: the running turn's per-call
    # checkpoint, on its PROMPT - the same JSON as `resume_state` (the gathered
    # tool calls, the write record, the repeat digests, plus the call in flight
    # if any), encrypted with the user's key. Rewritten around every tool call;
    # cleared when the attempt ends (an error reply then holds it as
    # `resume_state`) and when a new prompt is sent. A prompt whose turn is
    # `running` with a stale heartbeat offers Continue from it.
    turn_checkpoint = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0155: why a `paused` turn waits
    # (`TurnWaitReason`: tool_limit | desktop | user_choice | tool_confirm).
    # NULL unless `turn_status` is `paused`. Not sensitive; the question's
    # numbers live in the encrypted checkpoint.
    turn_wait_reason = sa.Column(sa.Text, nullable=True)
    # Migration 0157: the `turn_id` the live frames of the
    # prompt's current attempt carry, written when the attempt is bound, so a
    # process that did not start the turn can follow its frames.
    turn_frame_id = sa.Column(sa.Text, nullable=True)
    # Migration 0158: the chat runner queue. `turn_request`
    # is what a runner needs to run the queued prompt besides the prompt itself
    # (NULL: the prompt is still being stored, no runner takes it);
    # `turn_queued_at` is when the attempt entered the queue (claimed oldest
    # first); `turn_runner_id` the runner running it; `turn_requeues` how many
    # times the turn was put back after its runner died (at most 2).
    turn_request = sa.Column(JSONB(none_as_null=True), nullable=True)
    turn_queued_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    turn_runner_id = sa.Column(UUID(as_uuid=True), nullable=True)
    turn_requeues = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    # Migration 0168: when the turn paused, on its PROMPT; NULL
    # unless `turn_status` is `paused`. A question the employee leaves
    # unanswered (`turn_wait_reason` `user_choice`) expires USER_CHOICE_EXPIRY_SECONDS
    # after this.
    turn_paused_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # Migration 0168: the questions the `ask_user` tool put to the
    # employee during this ASSISTANT message's turn and what they chose -
    # JSON, encrypted with the owner's key like `content`. NULL for almost every
    # message. The collapsed "You chose: ..." cards of a reloaded conversation.
    user_choices = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0195: the secrets the answer's turn handed to the
    # reveal box under it (a new webhook automation's trigger and signing secrets) -
    # JSON, encrypted with the owner's key like ``content``. NULL for almost every
    # message, and again once the employee dismissed them or the housekeeping pass
    # dropped them. Only the owner reads them (``backend.services.message_secrets``).
    secret_items = sa.Column(sa.LargeBinary, nullable=True)
    # When the secrets go (set with them, ``MESSAGE_SECRET_TTL_SECONDS`` after the answer).
    # Kept after ``secret_items`` is cleared: non-NULL with ``secret_items`` NULL is how a
    # reload knows a box was there and reads "Secret no longer available".
    secret_items_expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # Migration 0220: on a PROMPT, the secrets the employee typed into an ``ask_user`` secret
    # question during its turn - JSON ``[{id, value, tool, server_id, origin, call_id}]``, sealed
    # with the owner's key. NULL for almost every message; cleared whenever the turn ends in any
    # way (``backend.services.turn_secrets``). Nothing else holds a value.
    secret_answers = sa.Column(sa.LargeBinary, nullable=True)
    # Migration 0214: on an ASSISTANT message (an answer or the error reply of a failed
    # step), which step of a chained turn it is - 1 for the second persona's bubble, 2 for
    # the third. NULL on the first bubble of every turn and on every message written before
    # chaining, so a single-persona turn stores exactly what it always did. A reload tells a
    # chained step (a new bubble) from a retry of the same step (same value, or NULL again)
    # by it. On a PROMPT (user message) it is the step the turn is running now (written when a
    # step starts), read by the writers that store a reply outside the turn's own run.
    chain_step = sa.Column(sa.SmallInteger, nullable=True)
    # Migration 0214: the persona a chained turn's step was written by (a reply's own, error
    # replies included). SET NULL when the persona is deleted.
    chain_persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Migration 0212: on a message COPIED by a branch, the state its source reply had
    # (`error` | `clarification`), kept here because the live markers come from the
    # audit row, which a copy never carries. NULL on every other message.
    copied_answer_status = sa.Column(sa.Text, nullable=True)
    # Migration 0212: on a copied ANSWER, the persona that wrote it (from the source's
    # routed trace, or the source row's own value), for the thread's persona badge,
    # since the copy has no trace rows. SET NULL when the persona is deleted.
    copied_persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="SET NULL"),
        nullable=True,
    )


class MessageAttachment(Base):
    """Encrypted binary attachment (e.g. image) for a single chat message.

    The bytes are always encrypted under the same per-user HKDF-SHA256 DEK
    as ``messages.content`` (``backend.services._conversations_crypto``) —
    unchanged by the ``BlobStore`` split below; the store only ever holds
    ciphertext.

    Storage location is row-scoped, not process-scoped (see
    migration 0101, ``backend/storage/``, and ARCHITECTURE.md's
    "Attachment storage" section): ``storage_backend`` says which
    ``BlobStore`` backend THIS row's bytes live under, so a fleet can carry
    rows written under different backends over time. ``postgres`` (the
    only backend implemented) keeps ciphertext directly in
    ``data``; a future ``filesystem``/``s3`` row instead has ``data IS
    NULL`` and a non-empty ``object_key`` pointing at the external
    location — the CHECK constraint below (mirrored in migration 0101,
    tightened to constrain all three columns
    together, not just ``storage_backend``/``data``) enforces that a row
    is always internally consistent with itself. Never read/write
    ``data``/``object_key`` directly outside
    ``backend.services._conversations_persistence``/``conversations.py`` —
    go through ``backend.storage.get_blob_store()`` (write) or the row's
    own ``storage_backend`` (dual-read).

    ON DELETE CASCADE on ``message_id`` means the conversation retention reaper
    cleans attachments automatically when their parent message is removed.
    The reaper (and every conversation/user delete) collects each
    about-to-be-removed attachment's ``(storage_backend, object_key)``
    BEFORE that cascade runs, but calls ``BlobStore.delete`` only AFTER the
    row delete has committed — so a failed commit
    never leaves a row whose blob was already deleted out from under it;
    the reverse risk (a stray orphaned object after a delete that commits
    fine) is accepted and left for a future reconciliation sweep.
    """

    __tablename__ = "message_attachments"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("storage_backend", StorageBackend),
            name="ck_message_attachments_storage_backend",
        ),
        sa.CheckConstraint(
            sql_in("origin", AttachmentOrigin),
            name="ck_message_attachments_origin",
        ),
        sa.CheckConstraint(
            "message_id IS NOT NULL OR user_id IS NOT NULL",
            name="ck_message_attachments_pending_owner",
        ),
        sa.Index(
            "ix_message_attachments_conversation",
            "conversation_id",
            postgresql_where=sa.text("conversation_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_message_attachments_user",
            "user_id",
            postgresql_where=sa.text("user_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_message_attachments_pending",
            "created_at",
            postgresql_where=sa.text("message_id IS NULL"),
        ),
        sa.CheckConstraint(
            "(storage_backend = 'postgres' AND data IS NOT NULL AND object_key IS NULL) "
            "OR (storage_backend <> 'postgres' AND data IS NULL AND object_key IS NOT NULL "
            "AND object_key <> '')",
            name="ck_message_attachments_backend_data_consistency",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # NULL only for a PENDING upload (migration 0138): a file
    # sent through `POST /api/conversations/.../attachments` and not yet
    # bound to a message by a chat frame's `attachment_ids`. A pending row
    # records its owner and (when known) conversation instead, and a reaper
    # deletes it after `PENDING_UPLOAD_TTL_SECONDS`.
    message_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    media_type = sa.Column(sa.Text, nullable=False)
    data = sa.Column(sa.LargeBinary, nullable=True)  # encrypted bytes; NULL off-postgres
    # Which BlobStore backend holds this row's bytes. Every
    # row defaults to postgres; only a future filesystem/s3 write sets this
    # to anything else.
    storage_backend = sa.Column(
        sa.Text, nullable=False, server_default=StorageBackend.POSTGRES.value
    )
    # Opaque, sharded key (backend.storage.build_object_key) for a real
    # object-store backend. Always NULL for a postgres row, always
    # a non-empty string for every other backend (enforced by the CHECK
    # above).
    object_key = sa.Column(sa.Text, nullable=True)
    byte_size = sa.Column(sa.Integer, nullable=False)
    # Where the file came from (migration 0138): an `upload`
    # (the employee's, or an image a tool returned) or a `sandbox_output`
    # (a file an execution environment delivered with a reply).
    origin = sa.Column(
        sa.Text,
        nullable=False,
        default=AttachmentOrigin.UPLOAD.value,
        server_default=AttachmentOrigin.UPLOAD.value,
    )
    # Original filename; populated for document attachments, NULL for images.
    filename = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ConversationDraft(Base):
    """The composer text an employee saved as a draft (part 2).

    One row per conversation (``conversation_id`` is the key): saving again
    overwrites. Text only, encrypted with the owner's key like a message; kept
    until a send in the conversation deletes it (in the same transaction that
    stores the prompt), the employee discards it, or the conversation goes
    (cascade). ``user_id`` is the owner, for the key; both FKs cascade.
    """

    __tablename__ = "conversation_drafts"

    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    content = sa.Column(sa.LargeBinary, nullable=False)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ConversationPersona(Base):
    """One persona pinned/scoping a conversation's routing.

    An attachment join, not ownership. The
    selection is the routing container and is REQUIRED: a conversation is
    created with one or more personas selected (the first chat frame's
    ``persona_ids``). With one persona selected it answers every turn; with
    several, the Supervisor picks one per turn; a skill the
    employee invokes runs under the first selected persona offering it.
    There is no automatic mode. ``UNIQUE(conversation_id, persona_id)`` only rejects
    selecting the same persona twice for the same conversation.

    Both FKs CASCADE (decided 2026-09-03):
    deleting a persona removes it from every conversation's selection
    silently — like a persona the user has since been disconnected from, or
    one that is disabled, it drops out of the routing set; a conversation
    whose every persona is gone refuses new turns (``persona_required``)
    until the user picks a new selection for it (the re-pick —
    ``PUT /api/conversations/{id}/personas``, which replaces these rows and
    is allowed only while none of them is still usable) or starts another.
    Deleting
    a conversation removes its own selection rows (ordinary cascade,
    mirrors ``messages.conversation_id``). A
    conversation's selection is a pointer INTO the persona catalog, not
    part of its definition, so there is nothing to protect by blocking a
    persona delete (rejected) or by tombstoning the
    conversation (also rejected).

    ``position`` records the selection order set at
    persist time (``backend/services/_conversations_personas.py``'s
    ``persist_conversation_personas``, from the client's own list index).
    Every row from one call to that function shares a single
    transaction-constant ``created_at`` (Postgres's ``now()`` is stable
    within a transaction) and a UUIDv4 ``id`` carries no ordering either —
    ``position`` is the only column that actually preserves which persona
    was selected first, which matters when several personas are selected
    (the routing prompt, the "first persona that offers a skill" rule and
    the UI chips all follow selection order).

    Written only by ``backend/services/_conversations_personas.py`` — the
    ``Conversation.personas`` viewonly relationship does not exist since
    nothing read it; reads go
    through ``personas_by_conversation``/``_supervisor.live_selection``
    directly, which return the richer, ``available``-flagged/purpose-built
    shapes those call sites actually need.
    """

    __tablename__ = "conversation_personas"
    __table_args__ = (
        sa.UniqueConstraint(
            "conversation_id", "persona_id", name="uq_conversation_personas_conversation_persona"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Selection order within one persist call — see the
    # class docstring. Set from the client's list index; NOT unique (nothing
    # requires it to be, since it's scoped per-conversation by construction —
    # one persist call per conversation, ever).
    position = sa.Column(sa.SmallInteger, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class MessageAnswerCheck(Base):
    """The Answer check of one assistant answer: a claim while a reviewing model runs,
    then its verdict.

    One row per message (``message_id`` is the key), so a second click cannot start a
    second check. ``status`` ``running`` holds the claim (``claim_token`` says whose,
    ``claimed_at`` when - a claim past ``ANSWER_CHECK_CLAIM_TIMEOUT_SECONDS`` is abandoned and
    taken over); ``done`` holds ``result``, the verdict as JSON encrypted with the owner's
    key like ``messages.content``. ``audit_event_id`` names the check's own audit row (no
    foreign key: the audit tables are append-only); ``model`` is the name of the model that
    wrote it. The row goes with its message (cascade: conversation or user delete).
    """

    __tablename__ = "message_answer_checks"
    __table_args__ = (
        sa.CheckConstraint("status IN ('running', 'done')", name="ck_message_answer_checks_status"),
        sa.CheckConstraint(
            "(status = 'done') = (result IS NOT NULL)", name="ck_message_answer_checks_result"
        ),
    )

    message_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = sa.Column(sa.Text, nullable=False)
    claim_token = sa.Column(UUID(as_uuid=True), nullable=False)
    claimed_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    result = sa.Column(sa.LargeBinary, nullable=True)
    model = sa.Column(sa.Text, nullable=True)
    audit_event_id = sa.Column(UUID(as_uuid=True), nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
