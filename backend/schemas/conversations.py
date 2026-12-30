from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.constants import (
    ENVIRONMENT_ATTACHMENT_MAX_BYTES,
    MAX_CONVERSATION_PERSONAS,
    MAX_CONVERSATION_TITLE_LENGTH,
)
from backend.db.constants import ConversationActivity
from backend.schemas.usage import UsageOut


class TraceEventOut(BaseModel):
    event_type: str
    sequence: int
    actor: str
    payload: dict | None
    ts: datetime = Field(validation_alias="timestamp")

    model_config = {"from_attributes": True}


class MessageImageOut(BaseModel):
    data: str  # base64-encoded attachment bytes
    media_type: str
    filename: str | None = None  # populated for document attachments; None for images
    # The attachment's id: what `GET /api/conversations/{id}/
    # attachments/{attachment_id}` takes. Null on a payload that predates it.
    id: UUID | None = None


class MessageFileOut(BaseModel):
    """A file attached to a message that is NOT inlined as base64: a sandbox-only upload (a media
    type the model cannot read,
    sent to an execution environment) or a file an execution environment
    delivered with a reply. Metadata only; the bytes come from
    ``GET /api/conversations/{conversation_id}/attachments/{id}``, which
    serves a raster image inline and everything else as a download.

    ``media_type`` is the type recorded when the file was stored: for a
    delivered file, sniffed from its bytes, never from its extension.
    ``origin`` is ``upload`` or ``sandbox_output``."""

    id: UUID
    filename: str | None = None
    media_type: str
    byte_size: int
    origin: str = "upload"


class UploadedAttachment(BaseModel):
    """Answer of the attachment upload route: the file is
    stored as a PENDING upload; send ``attachment_id`` in a chat frame's
    ``attachment_ids`` to attach it to that message. An upload not sent within
    24 hours is deleted."""

    attachment_id: UUID
    filename: str | None = None
    media_type: str
    byte_size: int


# A chat turn's explicit state, stored on its prompt.
TurnStatusOut = Literal["queued", "running", "paused", "ended"]


class MessageRetryOut(BaseModel):
    """Whether the conversation's latest user message may be re-run now
    — decided by the server with the same rule a `retry_of`
    is enforced by (`retry_eligibility`); the client only renders it."""

    # A `retry_of` naming this message would be accepted now.
    allowed: bool
    # The explicitly mutating tools its attempts dispatched, as
    # `"<tool> (<server>)"`; null when that cannot be determined — the
    # client then asks a generic "may already have run tools" confirm.
    wrote_tools: list[str] | None = None
    # The `/` skill the latest attempt invoked; a retry re-sends it (null:
    # none). Read from the attempt's audit trail, so a pause or a dropped
    # connection — no reply, no trace on the message — keeps it.
    skill_id: UUID | None = None
    # The prompt's latest attempt may still be running on
    # another connection — the same rule `retry_eligibility` refuses ↻
    # Retry by (`turn_may_be_running`): no outcome recorded since its last
    # heartbeat, and that heartbeat fresh (or, a prompt with no heartbeat,
    # stored under 30 minutes ago). Show neither ↻ Retry nor "no answer".
    # (Replaces `may_be_running`.)
    running: bool = False
    # How long ago that attempt's turn last beat, in ms,
    # measured by the server on the database's clock (so the client's clock
    # never matters; the client ticks it on locally between reads) — set
    # while the latest attempt has no recorded outcome and a heartbeat:
    # still running (`running`), or stopped because its process died
    # (`running` false). Null otherwise, and for a prompt stored before the
    # heartbeat.
    heartbeat_age_ms: int | None = None
    # Continue is offered next to ↻ Retry — the prompt's latest
    # attempt failed with a retryable error after at least one tool call, and
    # its calls (with the results the model was sent) are stored. A
    # `resume_of` naming this message would be accepted now. Only meaningful
    # while `allowed`; false for every prompt that made no tool call.
    can_continue: bool = False
    # The prompt's explicit turn state (queued | running | paused |
    # ended); null for a prompt stored before it existed. `running` above still
    # decides whether the turn is alive (a `running` status with a stale
    # heartbeat is a turn that died - Continue is offered when it kept a
    # checkpoint, `can_continue`).
    turn_status: TurnStatusOut | None = None
    # The code the latest attempt ended with (its recorded
    # `turn_error`), when it recorded one - `stopped` means the user stopped the
    # turn (a quiet note, not a failure). Null otherwise.
    last_error_code: str | None = None
    # The latest attempt was stopped by the employee while a call ran in a sandbox with
    # background processes: they were restarted, and the stopped turn shows one quiet line.
    workspace_daemons_restarted: bool = False


class MessageRunRetryOut(BaseModel):
    """↻ Retry / Continue of the FAILED automation run a delivery-thread
    message belongs to — set on the failed run's last message of
    its delivery thread, for the run's owner. The server decides; the client
    renders and calls
    ``POST /api/automations/{automation_id}/runs/{run_id}/retry|continue``."""

    automation_id: UUID
    run_id: UUID
    can_retry: bool = False
    can_continue: bool = False
    # The run already made a write: Retry asks "This run already ran … —
    # retry anyway?" first; ``wrote_tools`` names them.
    wrote: bool = False
    wrote_tools: list[str] = []


class UserChoiceOptionOut(BaseModel):
    """One option of an ``ask_user`` question. Both fields are
    PLAIN TEXT written by the model: a client renders them as text, never as
    markup or a link."""

    label: str
    description: str | None = None


class SecretItemOut(BaseModel):
    """One secret of the reveal box under an answer, WITHOUT its value:
    what the frame and a reloaded message carry. The value is fetched on Reveal from an
    owner-only route (``SecretValueOut``), so it never rides a frame or the bus. ``label``
    names it ("Webhook secret for Daily digest"); ``url``, ``auth_mode`` and
    ``signature_header`` are what the box shows beside it and are not secret."""

    id: UUID
    label: str
    url: str | None = None
    auth_mode: str | None = None
    signature_header: str | None = None


class SaveAsSuggestionOut(BaseModel):
    """The chip under an answer: ``kind`` picks the label ("Save as a skill" /
    "Automate this"), ``request`` is the one line it sends as the employee's next message
    and shows as its tooltip."""

    kind: Literal["skill", "automation"]
    request: str


class MessagePatchIn(BaseModel):
    """``PATCH .../messages/{id}``: the employee's x on the chip. The only
    thing a message patch does today is clear the stored suggestion."""

    dismiss_save_as_suggestion: Literal[True]


class SecretValueOut(BaseModel):
    """The value of one secret, from the owner-only Reveal route."""

    id: UUID
    value: str


class UserChoiceOut(BaseModel):
    """A question the ``ask_user`` tool put to the employee during an answer's
    turn, and how it ended: the card collapses to "You chose: ..."
    (``answered``) or "No answer, skipped" (``skipped`` - they pressed Skip - or
    ``expired`` - nobody answered within 24 hours). ``answer`` holds the labels
    chosen (always among ``options``), ``other_text`` what they typed under
    Other. Stored with the answer message, encrypted with the owner's key."""

    question: str
    options: list[UserChoiceOptionOut]
    multiple: bool = False
    allow_other: bool = True
    outcome: Literal["answered", "skipped", "expired"]
    answer: list[str] = []
    other_text: str | None = None
    # A SECRET question (decision 2026-12-29): the card collapses to "You gave: <label>" (or "No
    # answer, skipped"). The value is never stored here - only what it was for and where it goes.
    secret: bool = False
    label: str | None = None
    origin: str | None = None
    tool: str | None = None


class UserChoiceSecretOut(BaseModel):
    """What the card of a SECRET question shows beside the question: the label of the value, the
    tool that will use it ("Browser workspace · browser_type") and the site it is for. Plain text
    written by the model; never a value."""

    label: str
    tool: str
    origin: str | None = None


class MessagePersonaOut(BaseModel):
    """The persona that wrote a COPIED answer (a branch carries no trace rows), read at its
    current name and icon: what the persona badge over the answer draws."""

    id: UUID
    name: str
    icon_url: str | None = None


class AnswerCheckIssueOut(BaseModel):
    """One problem the Answer check found in an answer."""

    severity: Literal["minor", "major", "critical"]
    # The words of the answer the problem is about, as the reviewer quoted them.
    quote: str
    problem: str
    # The quote was found in the answer's text (the client highlights it); an
    # unmatched quote is still shown, never clickable.
    quote_matched: bool = True


class AnswerCheckOut(BaseModel):
    """The state of an answer's Answer check, for the thread under the answer.

    ``available``: the button is offered. ``running``: a check is in progress (the client
    reads again until it changes). ``done``: ``verdict`` and ``issues`` are the stored
    result and ``usage`` what the check used (by the viewer's Show-usage boxes).
    Null on a message that offers no check.
    """

    state: Literal["available", "running", "done"]
    verdict: Literal["holds_up", "doubts", "likely_wrong"] | None = None
    issues: list[AnswerCheckIssueOut] = []
    usage: UsageOut | None = None


class MessageOut(BaseModel):
    # The stored message's id: a reloaded conversation
    # names its latest unanswered prompt in a chat frame's `retry_of`.
    id: UUID
    sequence: int
    role: str
    content: str
    # The stored text cannot be decrypted (a damaged ciphertext, a
    # key that does not match). `content` is then empty and the clients draw one
    # quiet "This message can't be read." line instead; never treat it as text.
    unreadable: bool = False
    created_at: datetime
    trace_events: list[TraceEventOut] = []
    # Set only on an answer copied by a branch, whose persona badge cannot come from
    # trace rows; absent (null) once that persona is deleted, and on every other message.
    persona: MessagePersonaOut | None = None
    is_error: bool = False
    is_clarification: bool = False
    images: list[MessageImageOut] = []
    # Files not inlined above: sandbox-only uploads and the
    # files an execution environment delivered with this reply.
    files: list[MessageFileOut] = []
    # Set on both messages of an automation run. The client groups
    # messages by this value to draw a "New run" divider wherever it changes.
    automation_run_id: UUID | None = None
    # Set on the conversation's latest user message only.
    retry: MessageRetryOut | None = None
    # Set on a failed automation run's last message of its
    # delivery thread (the failure message), for the run's owner.
    run_retry: MessageRunRetryOut | None = None
    # The next-prompt suggestion stored with this answer, set ONLY
    # on the conversation's latest message (sending anything makes it stale).
    suggested_prompt: str | None = None
    # The "Save as a skill" / "Automate this" chip stored with this answer,
    # set ONLY on the conversation's latest message (like `suggested_prompt`).
    save_as_suggestion: SaveAsSuggestionOut | None = None
    # The questions the `ask_user` tool put to the employee during
    # this answer's turn, with what they chose, oldest first. Empty almost always.
    user_choices: list[UserChoiceOut] = []
    # The reveal box's secrets of this answer, WITHOUT their values (Reveal
    # fetches one), while they are still held. Empty almost always.
    secrets: list[SecretItemOut] = []
    # A reveal box was here and its secrets are gone (dismissed, or past
    # their 24 hours): the thread reads "Secret no longer available - rotate it on the
    # Automations screen." False almost always.
    secrets_unavailable: bool = False
    # This assistant answer ended on the model's output limit and
    # is stored as the partial text. Continue is offered on it only while it is
    # the conversation's latest message.
    cut_off: bool = False
    # Why — `length` (Continue is offered) or `context_window` (the
    # conversation is too long for the model: Retry only). Null when not cut off.
    # `stopped` - the user pressed Stop while the answer was being
    # written ("You stopped this answer": Continue and Retry).
    cut_off_reason: Literal["length", "context_window", "stopped"] | None = None
    # The run that wrote this answer replaced some earlier tool
    # results with stubs to make room - the thread draws one quiet line under
    # it ("Some earlier tool results were compacted to make room."). Stored on
    # the message when the turn ends.
    tool_results_compacted: bool = False
    # Which step of a CHAINED turn this assistant message is: 1 for the second persona's
    # bubble, 2 for the third. Null on the first bubble of every turn. A reload draws a
    # message whose step is higher than the one before it as a new bubble, never as a
    # retry of the earlier answer (a retry repeats the step it re-runs).
    chain_step: int | None = None
    # The tokens and estimated cost of this assistant answer, set
    # only when the caller's setting (or DEBUG grant) allows it - the server
    # leaves it null otherwise, and the cost fields out for "tokens only".
    usage: UsageOut | None = None
    # The thread shows its "Earlier messages were summarised" line
    # right after this message - the prompt of the turn that first summarised the
    # conversation. At most one message of a conversation carries it.
    summary_note: bool = False
    # The one-click Answer check of this assistant answer (null when it offers none).
    answer_check: AnswerCheckOut | None = None


class ConversationSummaryTextOut(BaseModel):
    """The conversation's rolling summary for "Show summary" - the
    text the model is given in place of the older messages. Owner only."""

    text: str
    updated_at: datetime | None = None


class ConversationPersonaChip(BaseModel):
    """One selected persona, for the conversation-list row chip. Read-only display — never used to
    derive
    routing; the Supervisor reads the selection itself, not this shape.

    ``available`` is True iff the
    requesting user is still connected to this persona and it is enabled —
    the same set ``GET /api/personas`` lists. A selected
    persona that has since been disabled or disconnected still shows in the
    selection (the selection itself never silently drops an entry) but with
    ``available=False``, because ``Supervisor.run`` no longer routes to it;
    a conversation whose every persona is unavailable refuses new turns
    (``persona_required``). Defaults True so a caller that hasn't computed the real
    predicate (e.g. a freshly-validated first-turn selection, where
    "accessible right now" was just proven) doesn't need to thread it.
    """

    id: UUID
    name: str
    icon_url: str | None = None
    available: bool = True
    # The persona attaches an execution environment, so a
    # conversation that selects it accepts sandbox-only files.
    attaches_environment: bool = False
    # The persona attaches an environment OR a service, so a
    # conversation that selects it accepts sandbox-only files.
    attaches_file_tools: bool = False


class ConversationSummary(BaseModel):
    id: UUID
    created_at: datetime
    last_message_at: datetime
    message_count: int
    title: str | None = None
    pinned: bool = False
    # The sidebar dot, derived from the database (and this
    # process's runner) at read time - busy | needs_input | ready | failed |
    # stopped, or null for none / already seen. See
    # ``backend.services.conversation_activity``.
    activity: ConversationActivity | None = None
    # The persona selection pinning/scoping this conversation's routing.
    # Empty = Automatic. Order matches selection
    # order (oldest-selected first).
    personas: list[ConversationPersonaChip] = []
    # Non-null when this conversation is an automation's persistent conversation
    # (follow) — lets the client group automation conversations
    # into their own sidebar section instead of mixing them with normal chats.
    # ALSO non-null when this conversation is a
    # per_run/single DELIVERY thread for that automation (previously
    # invisible — only the always-on monitoring thread carried this field;
    # see ``automation_run_id`` below for how to tell the two apart).
    automation_id: UUID | None = None
    # Non-null ONLY for a delivery thread — the
    # specific ``automation_runs`` row whose delivery step posted to this
    # conversation (the most recent one, for a "single"-mode thread a run
    # reuses across many runs). NULL for the automation's own always-on
    # MONITORING conversation (automation_id set, this field not) and for
    # every ordinary, non-automation conversation (neither field set).
    automation_run_id: UUID | None = None
    # True iff this conversation is an automation instance's MONITORING
    # conversation — the run record the engine appends every run to. Explicit rather than inferred
    # from automation_id/
    # automation_run_id (ConversationDetail does not carry those): such a
    # conversation is read only and offers no persona re-pick, unlike an
    # unpinned delivery thread.
    is_monitoring: bool = False
    # Non-null when this conversation was created by branching a single run out
    # of an automation's conversation. It is otherwise a fully
    # ordinary conversation (no automation_id, normal RBAC) — this field is
    # provenance only, for a quiet "Branched from <name>" breadcrumb.
    branched_from_automation_id: UUID | None = None
    # Resolved automation display_name for the breadcrumb, or None if the
    # source automation was since deleted (branched_from_automation_id is
    # ON DELETE SET NULL, so that case just shows no breadcrumb).
    branched_from_automation_name: str | None = None
    # Non-null when this conversation was made by "Branch" under an answer of
    # another conversation. The title is the source's CURRENT title (None when
    # it is untitled or cannot be read); the id is None once the source is
    # deleted, which drops the breadcrumb.
    branched_from_conversation_id: UUID | None = None
    branched_from_conversation_title: str | None = None


def _publish_title_max_length(schema: dict[str, Any]) -> None:
    """Publish ``maxLength`` on the string branch of ``ConversationPatch.title``."""
    for branch in schema.get("anyOf", [schema]):
        if branch.get("type") == "string":
            branch["maxLength"] = MAX_CONVERSATION_TITLE_LENGTH


class ConversationPatch(BaseModel):
    """Body of ``PATCH /api/conversations/{id}``: pin and/or rename. Both fields are optional, at
    least one is required. A title is
    trimmed and must not be empty or longer than
    ``MAX_CONVERSATION_TITLE_LENGTH`` (422)."""

    pinned: bool | None = None
    # The 200 cap is checked on the TRIMMED title in the validator below (so
    # trailing whitespace past the cap is not a 422); ``maxLength`` is still
    # published in the JSON schema's string branch for clients.
    title: str | None = Field(default=None, json_schema_extra=_publish_title_max_length)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("title must not be empty")
        if len(v) > MAX_CONVERSATION_TITLE_LENGTH:
            raise ValueError(f"title must be at most {MAX_CONVERSATION_TITLE_LENGTH} characters")
        return v

    @model_validator(mode="after")
    def _at_least_one(self) -> "ConversationPatch":
        if self.pinned is None and self.title is None:
            raise ValueError("send pinned, title, or both")
        return self


class ConversationPersonasUpdate(BaseModel):
    """Body of ``PUT /api/conversations/{id}/personas``: the
    new persona selection for a conversation that has none the caller can
    still reach. Same shape and cap as the first chat frame's
    ``persona_ids`` (``ChatIncomingMessage``), validated by the same rule
    (the caller's connected, enabled personas; order preserved)."""

    persona_ids: list[UUID] = Field(min_length=1, max_length=MAX_CONVERSATION_PERSONAS)


class ConversationPersonasResult(BaseModel):
    """Response of ``PUT /api/conversations/{id}/personas``:
    the conversation's new selection, as the same chips
    ``ConversationDetail.personas`` carries, and whether the conversation
    can take a turn now (true after a successful re-pick — every chosen
    persona was just proven reachable)."""

    personas: list[ConversationPersonaChip]
    turn_allowed: bool


class ActiveTurnQuestionOut(BaseModel):
    """The soft tool-call limit's question a PAUSED turn waits on: stored with the turn, so a
    reloaded tab or another device shows
    it - even after a server restart - and answers it with a ``tool_limit_reply``
    frame carrying ``request_id``. There is no time limit."""

    request_id: str
    calls_made: int
    soft_limit: int | None = None
    hard_limit: int | None = None


class ActiveTurnChoiceOut(BaseModel):
    """The ``ask_user`` question a PAUSED turn waits on: stored with
    the turn (encrypted), so a reloaded tab or another device shows the card and
    answers it with a ``user_choice_reply`` frame carrying ``request_id``. It
    expires 24 hours after the turn paused. Text is plain text, written by the
    model."""

    request_id: str
    question: str
    options: list[UserChoiceOptionOut]
    multiple: bool = False
    allow_other: bool = True
    # Set for a secret question: the card has one masked field instead of options.
    secret: UserChoiceSecretOut | None = None


class ActiveTurnConfirmArgumentOut(BaseModel):
    name: str
    value: str
    truncated: bool = False


class ActiveTurnConfirmOut(BaseModel):
    """The tool card a PAUSED turn waits on: stored with the turn
    (encrypted), so a reloaded tab or another device shows it and answers with a
    ``tool_confirm_reply`` frame carrying ``request_id``. It expires 24 hours after
    the turn paused and then counts as Decline. Plain text."""

    request_id: str
    tool: str
    server: str
    arguments: list[ActiveTurnConfirmArgumentOut] = []
    more_arguments: int = 0
    # Whether the card offers "Approve and don't ask again" (the
    # effective security profile allows it and the tool's admin setting is not Ask)
    # and whether the tool is classified destructive (then plain Approve is the
    # primary button). A client decides its buttons from these two alone.
    dont_ask_again_offered: bool = False
    destructive: bool = False


class ActiveTurnOut(BaseModel):
    """The conversation's turn that is queued, running or PAUSED right now
    what a client that reloads or reconnects shows -
     "Waiting to start…", "Working…" or the pause - and then follows live by
     sending a ``watch`` frame. Queued and running come from the process that
     runs the turn; a paused turn holds no task and is read from the database
     so it is reported after a restart too. Null when none (the
     stored prompt state is on ``MessageOut.retry``)."""

    status: Literal["queued", "running", "paused"]
    # Why a queued turn waits: every slot of every runner is taken (`capacity`),
    # the user is at their limit of running turns (`user_limit`), or no chat
    # runner is alive (`no_runner`; the turn starts when one returns). Why a
    # paused turn waits: the soft tool-call limit's question (`tool_limit`), or
    # the CollHive desktop app (`desktop`).
    wait_reason: (
        Literal[
            "capacity",
            "user_limit",
            "no_runner",
            "tool_limit",
            "desktop",
            "user_choice",
            "tool_confirm",
        ]
        | None
    ) = None
    turn_id: str | None = None
    user_message_id: UUID | None = None
    # The persona step of a chained turn the attempt is on (0: the first persona, or a turn
    # that is not chained). A turn stays reported until its task has finished and settled
    # (the closing frames out, up to `BUS_DELIVERY_BARRIER_SECONDS`), which is after its
    # answer is stored: a client tells "the next persona's step" (this is past the step of
    # the last stored answer) from "the answer just stored, finishing" (it is not).
    chain_step: int = 0
    # The stored question of a turn paused for `tool_limit`; null otherwise.
    question: ActiveTurnQuestionOut | None = None
    # The stored `ask_user` question of a turn paused for `user_choice`; null otherwise.
    choice: ActiveTurnChoiceOut | None = None
    # The stored tool card of a turn paused for `tool_confirm`.
    confirm: ActiveTurnConfirmOut | None = None


class ConversationDraftOut(BaseModel):
    """The conversation's saved composer draft (part 2)."""

    text: str
    updated_at: datetime


class ConversationDraftIn(BaseModel):
    """Body of ``PUT /api/conversations/{id}/draft``: blank or whitespace-only
    text is refused (422), and so is text over ``MAX_CONVERSATION_DRAFT_LENGTH``.
    The text is stored exactly as sent."""

    # The length is checked by the route (it answers with a sentence, not a
    # validation-error list): see ``save_conversation_draft``.
    text: str

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("draft must not be blank")
        return v


class ConversationDetail(ConversationSummary):
    messages: list[MessageOut]
    # The text the caller saved as a draft, or null.
    draft: ConversationDraftOut | None = None
    # When the rolling summary last changed (null: the conversation
    # has none) - a client that showed the text earlier re-reads it when this moves.
    summary_updated_at: datetime | None = None
    active_turn: ActiveTurnOut | None = None
    # True when at least one selected persona the caller can
    # still reach attaches an execution environment; only then does the
    # server accept sandbox-only files (any media type, up to
    # `sandbox_file_max_bytes` each, at most 5 per message) in this
    # conversation. The server is authoritative; the client uses this to pick
    # and refuse early.
    accepts_sandbox_files: bool = False
    sandbox_file_max_bytes: int = ENVIRONMENT_ATTACHMENT_MAX_BYTES


class DeleteAllResult(BaseModel):
    deleted_count: int


class DeleteGroupResult(BaseModel):
    """Response of ``DELETE /api/conversations/groups/{key}``:
    how many conversations the group delete removed and which — the client
    drops the open conversation if it was one of them."""

    deleted_count: int
    deleted_ids: list[UUID]


class ConversationGroup(BaseModel):
    """One group of the sidebar's persona-partitioned conversation view
    (decision 2026-10-20) — ``GET /api/conversations/groups``.

    ``key`` identifies the group on the paged read and the scoped delete:
    ``p:<persona id>`` (a conversation whose reachable selection is exactly
    that one persona), ``c:<persona ids, sorted, comma-joined>`` (exactly
    that set of two or more), or ``other`` (no reachable persona). ``name``
    is the persona's name, the combined name in the employee's persona-picker
    order (``A & B``, ``A, B & C``), or ``Other conversations``;
    ``persona_ids`` is in picker order. ``total`` counts every conversation
    in the group; ``deletable_count`` the ones a group delete removes
    (neither pinned nor an automation run log, and in a persona group not an
    automation result thread either). ``delivery_count`` counts
    the automation RESULT threads among ``total`` (a conversation an
    automation run delivered into, never its run log): the
    persona card lists those under Automations, so its Recent conversations
    count is ``total - delivery_count - run_log_count``. ``run_log_count``
    counts the automation RUN LOGS listed in a single-persona
    group whose automation is on the persona card: the card shows each as the
    "Run log" row under that automation, so they are not Recent conversations
    either. A run log whose automation is not on the card (dormant) is in the
    Other group, uncounted here, and stays a Recent row. Every run log of the
    group rides on the first page (outside the page size), and no later page
    repeats one. ``conversations`` is the
    first page (pinned first, then newest first); ``next_cursor`` is
    non-null while more follow (pass it to the paged read). The page holds
    as many unpinned non-delivery conversations as the page size, with any
    delivery threads newer than them interleaved, so a flood of deliveries
    never empties a page."""

    key: str
    kind: Literal["persona", "combined", "other"]
    name: str
    persona_ids: list[UUID]
    total: int
    deletable_count: int
    delivery_count: int = 0
    run_log_count: int = 0
    conversations: list[ConversationSummary]
    next_cursor: str | None = None


class ConversationGroupPage(BaseModel):
    """One page of ``GET /api/conversations/groups/{key}``."""

    conversations: list[ConversationSummary]
    next_cursor: str | None = None


class PromptHistoryItem(BaseModel):
    """One of the caller's own sent prompts."""

    message_id: UUID
    conversation_id: UUID
    text: str
    persona_id: UUID
    # The skill the turn invoked, from its `group_routed` trace row; None for a plain turn.
    skill_id: UUID | None = None
    sent_at: datetime


class PromptHistoryOut(BaseModel):
    """``GET /api/conversations/prompt-history``: newest first, identical texts
    collapsed to the newest. ``truncated`` is true when the scan cap was reached,
    so older prompts were not looked at."""

    items: list[PromptHistoryItem]
    truncated: bool = False


class BranchFromRunRequest(BaseModel):
    source_conversation_id: UUID
    automation_run_id: UUID


class BranchFromAnswerRequest(BaseModel):
    """The answer (an assistant message of the conversation in the path) to fork at."""

    message_id: UUID


class BranchFromRunResult(BaseModel):
    """Enough for the client to navigate straight to the new conversation."""

    conversation_id: UUID
    title: str | None = None


class AdminUserConversationsSummary(BaseModel):
    total_conversations: int
    total_messages: int
    oldest_at: datetime | None
    newest_at: datetime | None
