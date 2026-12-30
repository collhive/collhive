"""Pydantic models for the /ws/chat WebSocket protocol."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

# The retryable classification of an `error` frame's code lives
# in `backend.constants` (one table, also read by the service layer's retry
# rule); re-exported here for the protocol's readers.
from backend.constants import ERROR_CODE_RETRYABLE, error_retryable  # noqa: F401
from backend.db.constants import ConversationActivity, McpCredentialScheme
from backend.schemas.conversations import (
    ConversationPersonaChip,
    SaveAsSuggestionOut,
    SecretItemOut,
    UserChoiceOptionOut,
    UserChoiceOut,
    UserChoiceSecretOut,
)
from backend.schemas.usage import UsageOut


class ChatIncomingMessage(BaseModel):
    message: str
    detailed_view: bool = False
    conversation_id: UUID | None = None
    # Persona selection. Meaningful
    # ONLY on the first-turn frame, i.e. when `conversation_id` is absent —
    # that is the frame that creates the conversation. Sent on a later turn
    # (one that already carries a `conversation_id`), it is silently
    # ignored — the server always reads the selection back from
    # `conversation_personas`, never from the client, on every turn after
    # the first. A conversation left with no reachable persona gets a new
    # selection through `PUT /api/conversations/{id}/personas`,
    # never through this frame.
    persona_ids: list[UUID] | None = None
    # An explicitly invoked skill (the `/`
    # picker). Lasts this one turn. Must be an enabled skill a live-selected
    # persona of the conversation offers (else a `skill_not_invocable`
    # error frame); it runs under the first such persona in selection
    # order, with no Supervisor call even when several are selected.
    skill_id: UUID | None = None
    # The client's own id for this prompt. Optional: echoed as `turn_id` on the prompt's per-turn
    # frames (`text_chunk`, `response`, `tool_image`, `error`, …) so the
    # client can match them to the turn in flight; absent or not a short id
    # (letters, digits, `-`, `_`, at most 64), the audit id is echoed, as
    # for older clients. Never an audit or trace key.
    client_turn_id: str | None = Field(default=None, max_length=64)
    # The client asks for the debug payloads for THIS turn (the
    # DEBUG switch's state when the prompt was sent), so flipping the switch
    # takes effect on the next message with no reconnect. Honoured only for
    # a caller holding the per-user debug grant (`users.debug_enabled`,
    # `backend.services.debug_gate`); the old `?debug=` connect parameter is
    # retired.
    debug: bool = False
    # The employee's save-as chip sends its request as an ordinary message, but
    # that send must not touch the composer's saved draft: with this set the stored
    # prompt does not remove the conversation's draft. False (every other send) removes it.
    keep_draft: bool = False
    # Re-run a stored prompt: the id of
    # the conversation's LATEST user message, as the server sent it on that
    # turn's `error` / `needs_consent` / `needs_credential` frame
    # (`user_message_id`). The server stores no new user message: it reuses
    # that message's text and its stored attachments, and the frame's own
    # `message` and `attachments` are ignored. Requires `conversation_id`.
    # Refused with a `retry_not_allowed` error frame, storing nothing, when
    # the message is not this user's latest user message in this
    # conversation. The persona selection stays the conversation's; an
    # invoked skill comes from `skill_id`, as on any turn.
    retry_of: UUID | None = None
    # Finish a cut-off answer: the id of the conversation's LATEST
    # message, an assistant answer that ended on the model's output limit
    # (`ResponseFrame.cut_off` / `MessageOut.cut_off`, the id from
    # `ResponseFrame.message_id` / `MessageOut.id`). Requires `conversation_id`;
    # send `message` as an empty string — it, `skill_id`, `persona_ids` and
    # `attachment_ids` are ignored. The server asks the persona's model (the
    # one that wrote the answer, with its backups; no tools) to carry on
    # exactly where it stopped, streams the continuation as `text_chunk` frames
    # and appends it to the SAME stored message. The closing `response` frame
    # carries the WHOLE combined answer, the same `message_id`, and `cut_off`
    # (false once the continuation ended normally, true when cut off again).
    # A failure sends an `error` frame (no `user_message_id`) and changes
    # nothing; a message that may not be continued (not the latest, or not cut
    # off any more) is refused with `continue_not_allowed`.
    continue_of: UUID | None = None
    # Continue a failed turn from where it stopped: the id of the
    # conversation's LATEST user message, as for `retry_of` (`ErrorFrame.
    # user_message_id`), offered only when the failed attempt kept its tool
    # calls (`ErrorFrame.can_continue` / `MessageRetryOut.can_continue`).
    # Requires `conversation_id`; the frame's `message`, `skill_id`,
    # `persona_ids` and `attachment_ids` are ignored — the stored prompt, its
    # files and the attempt's persona and skill are used. The server replays
    # the attempt's tool calls and the results the model was sent to the
    # persona's model (none is dispatched again) and lets it carry on, with
    # tools; the turn streams like a retry's. A prompt that
    # may not be continued (not the latest, still running, no stored calls)
    # is refused with `resume_not_allowed`, storing and calling nothing. Not
    # together with `retry_of`.
    resume_of: UUID | None = None
    # Pending uploads made through the upload route,
    # bound to this turn's user message. Ignored on a retry.
    attachment_ids: list[UUID] | None = None


class TraceEventFrame(BaseModel):
    type: Literal["trace_event"] = "trace_event"
    event_type: str
    sequence: int
    actor: str
    payload: dict[str, Any]
    # The prompt's turn id, as on the other per-turn frames: a row written after the turn ended —
    # the first turn's
    # title — still reaches its own turn when the employee has sent the
    # next one. Absent on the Admin Assistant socket.
    turn_id: str | None = None
    # The event's own instant - the stored row's `timestamp`.
    # Absent from an older server.
    ts: datetime | None = None


class ReplyFile(BaseModel):
    """A file an execution environment delivered with the reply: the model wrote it to the
    sandbox's ``/work/out``. The reply
    is stored with it as an attachment (origin ``sandbox_output``);
    ``id`` is the attachment id for ``GET /api/conversations/{conversation_id}/
    attachments/{id}``, which streams the decrypted bytes (a raster image
    inline, everything else as a download). ``media_type`` was sniffed from
    the file's bytes, never taken from its name."""

    id: UUID
    filename: str
    media_type: str
    byte_size: int


class ResponseFrame(BaseModel):
    type: Literal["response"] = "response"
    content: str
    clarification: bool = False
    # Files delivered with this reply; empty for almost every
    # reply. Raster images are previewed by fetching the download route, not
    # through `tool_image` frames.
    files: list[ReplyFile] = []
    # True when this turn's built-in skill tools changed the
    # caller's personal skills; the client refetches its Skills lists (the
    # persona card, the / picker) without a reload. False almost always.
    skills_changed: bool = False
    # The next message the answer's turn suggested the employee may
    # send (`suggest_next_prompt`); the composer shows it as a ghost. Stored
    # with the answer. Null almost always, and on every non-`response` frame
    # (a failed turn stores no answer, so `error` carries none).
    suggested_prompt: str | None = None
    # The "Save as a skill" / "Automate this" chip the turn offered
    # (`suggest_save_as`); stored with the answer. Null almost always.
    save_as_suggestion: SaveAsSuggestionOut | None = None
    # The questions the `ask_user` tool put to the employee during
    # this turn, with what they chose, oldest first (stored with the answer).
    # Empty almost always.
    user_choices: list[UserChoiceOut] = []
    # The secrets this turn handed to the reveal box under the answer -
    # each item's id, label and non-secret details, NEVER its value (that is fetched on
    # Reveal from an owner-only route; the stored message holds it sealed). Empty almost
    # always, and on every non-`response` frame.
    secrets: list[SecretItemOut] = []
    # The stored assistant message's id — what a Continue names in
    # `continue_of`. Null on a frame that stored no answer.
    message_id: UUID | None = None
    # The answer ended on the model's output limit after some text
    # and was kept as it is (`finish_reason == 'length'`). The bubble shows
    # "This answer was cut off — the model reached its length limit." with
    # Continue and ↻ Retry. False almost always.
    cut_off: bool = False
    # Why — `length` (Continue offered) or `context_window` (the
    # conversation filled the model's context: Retry only, no Continue). Null
    # when `cut_off` is false.
    # `stopped` - the employee pressed Stop while the answer was
    # being written; the partial text is the answer ("You stopped this answer":
    # Continue and Retry).
    cut_off_reason: Literal["length", "context_window", "stopped"] | None = None
    # The run that wrote this answer replaced some earlier tool
    # results with stubs to make room; the bubble shows one quiet line ("Some
    # earlier tool results were compacted to make room."). Also stored on the
    # message (`MessageOut.tool_results_compacted`) so a reload keeps it.
    tool_results_compacted: bool = False
    # A Stop of this turn reached a sandbox with background processes and they were restarted
    # (their state - sign-ins, open pages - is lost): the bubble of a stopped answer shows one
    # quiet line. Only set on the stopped answer's frame.
    workspace_daemons_restarted: bool = False
    # What ↻ Retry of a cut-off answer needs, as on `ErrorFrame`:
    # the stored prompt (named in `retry_of`) and the explicitly mutating tools
    # the turn dispatched (the client asks before re-running them). Null / empty
    # on a Continue's frame.
    user_message_id: UUID | None = None
    wrote_tools: list[str] = []
    # The prompt's turn id: the client's `client_turn_id` echoed, else the
    # audit id.
    turn_id: str | None = None
    # The tokens and estimated cost of this answer, present ONLY
    # when the user's setting (or DEBUG grant) allows it - the key is left out
    # otherwise, and the cost fields out for "tokens only". The server decides.
    usage: UsageOut | None = None


class ErrorFrame(BaseModel):
    type: Literal["error"] = "error"
    code: str
    detail: str
    # The conversation the failure belongs to, set on a Stop the server stores
    # for a turn that is queued, paused or dead (the client may have sent it for a
    # conversation that is not the open one). A client ignores a frame naming
    # another conversation than the one it shows. Absent on a turn's own failure.
    conversation_id: UUID | None = None
    # The reveal-box items of the error reply, when a tool minted secrets
    # before the turn failed or was stopped (ids and labels only, never a value).
    secrets: list[SecretItemOut] = []
    # The error reply's stored id, set only together with `secrets`.
    message_id: UUID | None = None
    # The prompt's turn id: the client's `client_turn_id` echoed, else the
    # audit id.
    turn_id: str | None = None
    # Whether re-running the same prompt can fix this failure
    # (the model unavailable or interrupted, a transient upstream error).
    # False for input, validation and access errors. Decided by the code
    # alone — `ERROR_CODE_RETRYABLE` below is the one classification.
    retryable: bool = False
    # The explicitly mutating tools (`mutating` classified
    # True) this turn dispatched before it failed, each once, in dispatch
    # order — a dispatch that errored counts, since the write may have
    # landed upstream. Empty when none was. The client warns before a
    # retry when it is not empty; it never infers this itself.
    wrote_tools: list[str] = []
    # As on `ResponseFrame` — a turn can write a skill and then fail.
    skills_changed: bool = False
    # A Stop (code `stopped`) reached a sandbox with background processes and they were
    # restarted: the stopped turn's line says so quietly. False for every other error.
    workspace_daemons_restarted: bool = False
    # The stored user message this turn ran (null when the
    # failure came before it was stored). A retry names it in `retry_of`.
    user_message_id: UUID | None = None
    # The turn made at least one tool call before it failed and
    # its calls are stored, so Continue (`resume_of` = `user_message_id`) is
    # offered next to ↻ Retry. Sent only when true (absent: false) - a turn that
    # made no tool call, failed with a code no second try fixes, or could not
    # store them offers Retry alone.
    can_continue: bool = False


class NeedsConsentFrame(BaseModel):
    """A tool call needs the user's OAuth consent for an MCP server (the
    just-in-time consent flow). The turn pauses; nothing is stored as an
    answer. Modelled here so its fields reach `packages/types`
    through codegen — it replaced a hand-typed copy in `packages/types/index.ts`."""

    type: Literal["needs_consent"] = "needs_consent"
    mcp_server_id: UUID
    mcp_server_name: str
    reason: Literal["initial", "renewal", "insufficient_scope"]
    authorize_url: str
    state: str
    # The prompt's turn id.
    turn_id: str | None = None
    # The stored prompt, named in `retry_of` by the resend once
    # the employee has consented.
    user_message_id: UUID
    # A pause can always be resumed by re-running the prompt.
    retryable: bool = True
    # The explicitly mutating tools the prompt dispatched before
    # it paused (as on `ErrorFrame`). When not empty the client does not
    # resend automatically — a resend would run those writes again.
    wrote_tools: list[str] = []
    # As on `ResponseFrame` — a turn can write a skill, then pause.
    skills_changed: bool = False


class NeedsCredentialFrame(BaseModel):
    """A tool call needs the user's own credential for a per-user static MCP
    server. Same pause shape as `NeedsConsentFrame`, with a
    credential form in place of the OAuth popup."""

    type: Literal["needs_credential"] = "needs_credential"
    mcp_server_id: UUID
    mcp_server_name: str
    credential_scheme: McpCredentialScheme
    turn_id: str | None = None
    user_message_id: UUID
    retryable: bool = True
    wrote_tools: list[str] = []
    skills_changed: bool = False


class RecoveryFrame(BaseModel):
    """The turn's model is recovering on its own —
    sent whatever the Detailed view setting, so the pending bubble can say
    so. `llm_retrying`: one retry of the model's own (one frame
    per retry, at either level); `llm_fallback`: the move to the next backup
    model. No status; the full trace row still streams as a `trace_event`
    under Detailed view."""

    type: Literal["recovery"] = "recovery"
    event_type: Literal["llm_retrying", "llm_fallback"]
    # On `llm_fallback`, the backup's display name —
    # sent ONLY when this turn's trace streams to the client (Detailed view
    # on and allowed by `detailed_view_mode`, or the debug grant); absent
    # otherwise — under `locked_off`, unless the turn has the debug grant.
    # The bubble then reads
    # "Switched to the backup model (<name>)". on `llm_retrying`
    # too, the retried model's display name, under the same gate.
    model_name: str | None = None
    # On `llm_retrying`, ALWAYS sent (numbers only, no model
    # name — safe under `locked_off`): the wait before the retry in ms (the
    # bubble's countdown), and the retry's number of the model's
    # `max_retries`. Absent on `llm_fallback`.
    wait_ms: int | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    # The prompt's turn id, as on `trace_event` —
    # the client drops a frame naming another turn.
    turn_id: str | None = None


# Mirrors `backend.telemetry.progress.ProgressKind` (pinned by a unit test).
ProgressKindName = Literal[
    "routing", "routing_next", "thinking", "using_tool", "reading_results", "consulting"
]


class ProgressFrame(BaseModel):
    """What the turn is doing right now - the compact bubble's
    "Using Gmail..." line. Sent whatever the Detailed view setting, on a change
    of ``kind`` or of the name only; not stored, not audited. Carries a closed
    kind and at most a display name the trace would show this user: the MCP
    server's or environment's (``using_tool``, sent only after the access check
    allowed the call - a denied call sends nothing) or the consulted persona's
    (``consulting``, as on the ``consult`` frame). Never a tool name, an
    argument, a result or a skill name. The latest one is also in the
    ``turn_state`` frame's ``progress``, for a client that attaches late."""

    type: Literal["progress"] = "progress"
    # The prompt's turn id, as on the other per-turn frames.
    turn_id: str | None = None
    kind: ProgressKindName
    server_name: str | None = None
    persona_name: str | None = None


class TurnProgress(BaseModel):
    """The ``progress`` frame's payload as the ``turn_state`` frame carries it."""

    kind: ProgressKindName
    server_name: str | None = None
    persona_name: str | None = None


class EnvironmentStatusFrame(BaseModel):
    """An execution-environment session is starting for a tool call of this
    turn: ``starting`` while the call waits for the
    sandbox (its image, the runner, or a racing start), then ``ready`` or
    ``failed`` (with ``message``, fixed employee copy — never the model's tool error). Sent
    whatever the Detailed view setting, only while a start waits — a call
    that reuses a running session sends none. The employee UI (the
    "Starting «…» environment…" line) is separate."""

    type: Literal["environment_status"] = "environment_status"
    # The prompt's turn id, as on the other per-turn frames.
    turn_id: str | None = None
    # The environment's id: what the client keys its line on (two environments
    # may share a display name).
    environment_id: str | None = None
    # The environment's display name.
    environment: str
    state: Literal["starting", "ready", "failed"]
    message: str | None = None


class ToolLiveFrame(BaseModel):
    """A tool call of this turn may show a live view: sent when the call starts, only for a
    tool whose live view is on, only to the turn's owner, whatever the Detailed view setting.
    It carries ids and the access handle, never a picture or a line: the client shows nothing
    until it opens the view with ``POST /api/live-view/stream`` (the handle in the body) and the
    first frame arrives. A call of an automation run, or of Try it, sends none."""

    type: Literal["tool_live"] = "tool_live"
    # The prompt's turn id, as on the other per-turn frames.
    turn_id: str | None = None
    # The call's id (the same as on its trace row): what the client keys the view on.
    call_id: str
    # The tool's name and the service or environment it belongs to.
    tool: str
    server_id: str
    server_kind: Literal["service", "environment"]
    # What the view may carry: at most this many frames a second, of these kinds.
    max_fps: int
    kinds: list[Literal["frame", "text"]]
    # The signed access handle: sent back in the body of the stream request, never in a URL. It
    # names this user, this conversation and this call, and expires with the call's timeout.
    handle: str


class StreamResetFrame(BaseModel):
    """The answer shown so far is discarded and written again.

    Sent when the answer's stream failed AFTER text reached the client — the
    connection to the model dropped, or the model errored mid-answer. The
    client discards the turn's streamed text; the regenerated answer then
    streams as `text_chunk` frames, ending with `response` as usual. Sent at
    most once per turn, whatever the Detailed view setting; if the
    regeneration fails too, the turn ends with an `error` frame
    (`answer_interrupted`). The regeneration re-runs no tool: it writes the
    answer again from the results the turn already gathered."""

    type: Literal["stream_reset"] = "stream_reset"
    # The prompt's turn id, as on `text_chunk`.
    turn_id: str | None = None
    # `connection_dropped`: the connection to the model broke mid-answer;
    # `model_error`: the model reported an error mid-answer; `resumed`: the attempt that follows a
    # pause or a dead runner starts its text
    # over under the same turn id - nothing was regenerated.
    reason: Literal["connection_dropped", "model_error", "resumed"]
    # Which model writes the answer again: the persona's (or skill's)
    # backup model, or the same model when it has none.
    model: Literal["backup", "same"]


class SummarisedFrame(BaseModel):
    """Older messages were summarised for this turn.

    Sent, whatever the Detailed view setting, when a model call of the turn
    folded messages into the conversation's rolling summary. `first`: this is
    the conversation's first summary, so the thread draws "Earlier messages were
    summarised to keep this conversation going" at this turn's prompt (later
    updates are not drawn again). It carries no text: "Show summary" reads it
    from `GET /api/conversations/{id}/summary`, and a client that showed it
    earlier reads it again."""

    type: Literal["summarised"] = "summarised"
    turn_id: str | None = None
    first: bool


class ToolLimitPromptFrame(BaseModel):
    """The tool loop paused at the answer's soft tool-call limit: the employee is asked, inline in
    the bubble, whether the
    assistant should go on. Sent at most once per answer, whatever the
    Detailed view setting. The turn is PAUSED -
    it holds no task and has no time limit: the question is stored with it,
    sent again on ``watch`` (and read from ``active_turn.question``) after a
    reload or a server restart, and answered by a ``ToolLimitReply`` with the
    same ``request_id`` from any device (the first answer wins). Continue
    resumes the turn, which runs on to ``hard_limit`` without asking again;
    Stop here resumes it to write the answer from what was gathered. Never
    sent for an automation (nobody to ask)."""

    type: Literal["tool_limit_prompt"] = "tool_limit_prompt"
    # Echoed on the reply: it names the paused turn (the paused attempt's claim
    # token), so the reply is matched even when no process holds the turn.
    request_id: str
    # The prompt's turn id, as on the other per-turn frames.
    turn_id: str | None = None
    # Tool calls the answer has made so far (attempts, the consult included).
    calls_made: int
    soft_limit: int
    hard_limit: int | None


class ToolLimitReply(BaseModel):
    """Client -> server: the employee's answer to a ``ToolLimitPromptFrame``.
    ``continue`` true = Continue, false = Stop here. Not a chat
     turn: the server takes it for the caller's OWN paused turn (never another
     user's) and resumes it. The first answer wins; a reply for a turn already
     answered, stopped or unknown is dropped and, when ``conversation_id`` is
     given, answered with the conversation's current ``turn_state``."""

    type: Literal["tool_limit_reply"] = "tool_limit_reply"
    request_id: str
    turn_id: str | None = None
    conversation_id: UUID | None = None
    continue_: bool = Field(alias="continue")

    model_config = {"populate_by_name": True}


class UserChoicePromptFrame(BaseModel):
    """The ``ask_user`` tool asked the employee to choose: a card in
     the answer bubble - the question, a radio group (``multiple`` false) or
     checkbox group, each option's description under its label, an "Other" row
     with a text field when ``allow_other``, Submit and Skip. The turn is PAUSED
    it holds no task and waits up to 24 hours. The question is
     stored with it, sent again on ``watch`` (and read from ``active_turn.choice``)
     after a reload or on another device, and answered by a ``UserChoiceReply``
     with the same ``request_id`` from any device of the owner (the first answer
     wins). ``question`` and every option are PLAIN TEXT written by the model:
     render them as text, never as markup or links. Never sent for an automation
     (the tool is refused there)."""

    type: Literal["user_choice_prompt"] = "user_choice_prompt"
    # Echoed on the reply: it names the paused turn (the paused attempt's claim
    # token), so the reply is matched even when no process holds the turn.
    request_id: str
    turn_id: str | None = None
    question: str
    options: list[UserChoiceOptionOut]
    multiple: bool = False
    allow_other: bool = True
    # Set for a secret question (decision 2026-12-29): the card has ONE masked field, no options,
    # and answers with ``secret_value``. The assistant never sees what is typed.
    secret: UserChoiceSecretOut | None = None


class UserChoiceReply(BaseModel):
    """Client -> server: the employee's answer to a ``UserChoicePromptFrame``.
    ``declined`` true = Skip (the model gets ``{declined: true}``);
     otherwise ``answer`` holds the chosen option labels (each must be one of the
     offered options, none twice) and ``other_text`` what they typed under Other
     (only when the question allows it; at most 1000 characters). A single-choice
     question takes exactly one selection in all (a label or the Other text), a
     multiple one at least one. Validated server-side against the stored question;
     only the conversation's owner can answer, the first answer wins, and a reply
     to an answered, expired or unknown question - or an invalid one - is dropped
     and, when ``conversation_id`` is given, answered with the conversation's
     current ``turn_state``."""

    type: Literal["user_choice_reply"] = "user_choice_reply"
    request_id: str
    turn_id: str | None = None
    conversation_id: UUID | None = None
    answer: list[str] = []
    other_text: str | None = None
    declined: bool = False
    # A secret question's answer: the typed value (one non-empty string, at most 1024 characters),
    # sealed on the turn the moment it arrives; never echoed, logged or stored beyond that turn.
    secret_value: str | None = Field(default=None, repr=False)


class ToolConfirmArgument(BaseModel):
    """One argument of a tool card: its name, its value as text
    (shortened to 200 characters) and whether it was shortened."""

    name: str
    value: str
    truncated: bool = False


class ToolConfirmPromptFrame(BaseModel):
    """A tool that asks before running is about to be called: a card
    in the answer bubble with the tool's label, its server's display name and the
    arguments (the recorded form, long values shortened; ``more_arguments`` counts
    those left out), Approve and Decline. The turn is PAUSED: it holds
    no task and waits up to 24 hours (no answer counts as Decline). Stored with the
    turn, sent again on ``watch`` after a reload or on another device, and answered
    by a ``ToolConfirmReply`` with the same ``request_id`` from any device of the
    owner (the first answer wins). Several tools in one model response give one
    card at a time, in order. Every string is PLAIN TEXT: render it as text, never
    as markup or links. Never sent for an automation (it refuses a tool its owner
    did not pre-approve)."""

    type: Literal["tool_confirm_prompt"] = "tool_confirm_prompt"
    request_id: str
    turn_id: str | None = None
    tool: str
    server: str
    arguments: list[ToolConfirmArgument] = []
    more_arguments: int = 0
    # Offer a third choice, "Approve and don't ask again" (the effective
    # security profile allows it and the tool's admin setting is not Ask), and whether
    # the tool is classified destructive (plain Approve is then the primary button).
    # Clients decide the buttons from these two alone.
    dont_ask_again_offered: bool = False
    destructive: bool = False


class ToolConfirmReply(BaseModel):
    """Client -> server: Approve (``approved`` true), Approve and don't ask again
    (``approved`` and ``dont_ask_again`` true) or Decline of a
    ``ToolConfirmPromptFrame``. Only the conversation's owner can
    answer, the first answer wins, and a reply to an answered, expired or unknown
    card is dropped and, when ``conversation_id`` is given, answered with the
    conversation's current ``turn_state``."""

    type: Literal["tool_confirm_reply"] = "tool_confirm_reply"
    request_id: str
    turn_id: str | None = None
    conversation_id: UUID | None = None
    approved: bool
    # With `approved: true`, also stop asking for this tool (any
    # arguments) until the employee or an admin revokes it. The server honours it
    # only when the card offered it; otherwise it is a plain Approve.
    dont_ask_again: bool = False


class ConversationCreatedFrame(BaseModel):
    type: Literal["conversation_created"] = "conversation_created"
    conversation_id: UUID
    # The just-committed persona selection — server-authoritative, so the client never has to guess
    # at
    # (or lose) the selection it just made while waiting on a later
    # `ConversationDetail` fetch to confirm it. Empty for an Automatic
    # (unselected) conversation. Every entry is `available=True` — this
    # selection was validated as accessible to the caller in the same turn,
    # a few queries earlier (`resolve_validated_persona_selection`).
    personas: list[ConversationPersonaChip] = []


class TurnStateFrame(BaseModel):
    """Where a conversation's turn is: sent to a socket in answer
    to its ``watch`` frame, to every watcher when the turn waits for a slot
    (``queued``), starts (``running``), pauses (``paused``) and ends (``idle``).

    ``paused``: the turn holds no task and waits - ``wait_reason``
    ``tool_limit``: for the employee's answer to the soft tool-call limit's
    question (the ``tool_limit_prompt`` frame follows on ``watch``);
    ``desktop``: for the CollHive desktop app to connect ("Needs your desktop -
    open the CollHive desktop app to continue"), when a local tool was needed;
    ``user_choice``: for the employee's answer to a question the
    ``ask_user`` tool put to them (the ``user_choice_prompt`` frame follows on
    ``watch``). All can be Stopped; a new prompt counts as Stop.

    ``queued``: "Waiting to start…" - ``wait_reason`` says why (every slot of
    the server is taken: ``capacity``; the user's other conversations fill
    their limit: ``user_limit``). ``running``: "Working…" - ``turn_id`` is the id
    the turn's frames carry (a viewer that attaches late adopts it), and
    ``text`` the answer written so far, to show at once. ``idle``: no turn is
    queued or running on this server (it ended, or none ever ran)."""

    type: Literal["turn_state"] = "turn_state"
    conversation_id: UUID
    status: Literal["idle", "queued", "running", "paused"]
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
    text: str = ""
    # What the running turn is doing now (None: nothing yet, or the
    # answer text has begun).
    progress: TurnProgress | None = None


class StopFrame(BaseModel):
    """Client -> server: stop the conversation's turn, queued or running.
    Sent by any socket of the turn's owner, watching or not.
     Stopped while writing the answer: the partial text is saved as a stopped
     answer (``response`` with ``cut_off_reason`` ``stopped``). Between or during
     tool calls (or queued): the turn ends with an ``error`` frame of code
     ``stopped`` - Retry, and Continue when tool calls were checkpointed. When
     nothing runs the server answers with a ``turn_state`` frame."""

    type: Literal["stop"] = "stop"
    conversation_id: UUID


class WatchFrame(BaseModel):
    """Client -> server: subscribe this socket to a conversation's live frames
    - sent when the conversation is opened or the socket
    reconnects. The server answers with a ``turn_state`` frame, plus the
    ``tool_limit_prompt`` frame again when the turn waits for an answer to it.
    ``unwatch`` ends it. A socket that sends a prompt watches its conversation
    already."""

    type: Literal["watch", "unwatch"]
    conversation_id: UUID


class PresenceFrame(BaseModel):
    """Client -> server: the chat page of a device with notifications on says which
    conversation it shows and whether the page is visible, when either changes and every
    ``PUSH_PRESENCE_HEARTBEAT_SECONDS`` while visible. A device whose last report is fresh and names
    a conversation is not sent a notification about that conversation. ``device`` is the SHA-256
    (hex) of the device's push endpoint. No reply."""

    type: Literal["presence"] = "presence"
    device: str
    conversation_id: UUID | None = None
    visible: bool


class ConversationActivityFrame(BaseModel):
    """User channel: a conversation's sidebar dot
    changed. Sent to every chat socket of the owner (and no one else) on every
    turn transition - queued/running (``busy``), paused (``needs_input``), ended
    (``ready``, ``failed``, ``stopped``). ``activity`` is null when the
    conversation has no dot. No message content."""

    type: Literal["conversation_activity"] = "conversation_activity"
    conversation_id: UUID
    activity: ConversationActivity | None = None


class ConversationSeenFrame(BaseModel):
    """Both ways on the user channel. Client -> server:
    the owner has seen the conversation's latest reply (they opened it, or its
    turn ended on screen while the page was visible). Server -> every chat
    socket of the owner: clear that conversation's end dot (``ready``,
    ``failed``, ``stopped``); a busy or waiting dot stays."""

    type: Literal["conversation_seen"] = "conversation_seen"
    conversation_id: UUID


class ConversationAddedFrame(BaseModel):
    """User channel: a conversation was created (by a turn on any device);
    the sidebar fetches it. (Not ``conversation_created``, which is the sending
    socket's own first-turn frame.)"""

    type: Literal["conversation_added"] = "conversation_added"
    conversation_id: UUID


class ConversationRenamedFrame(BaseModel):
    """User channel: the owner renamed a conversation."""

    type: Literal["conversation_renamed"] = "conversation_renamed"
    conversation_id: UUID
    title: str


class ConversationTitleUpdatedFrame(BaseModel):
    """User channel: a conversation's generated title is ready."""

    type: Literal["conversation_title_updated"] = "conversation_title_updated"
    conversation_id: UUID
    title: str


class ConversationDeletedFrame(BaseModel):
    """User channel: a conversation was deleted."""

    type: Literal["conversation_deleted"] = "conversation_deleted"
    conversation_id: UUID


class AutomationRunStateFrame(BaseModel):
    """User channel: one of the owner's automation runs started or finished (any
    terminal status). Ids and the status only - never content. The chat's
    Dashboard reads again on it; the sidebar ignores it."""

    type: Literal["automation_run_state"] = "automation_run_state"
    instance_id: UUID
    run_id: UUID
    status: str


class ResyncFrame(BaseModel):
    """Server -> client: frames may have been missed - the
    process's bus connection dropped and came back, or a frame of the turn
    arrived out of sequence. The client re-reads what it shows: the
    conversation list and, when ``conversation_id`` names the open one (or is
    null), that conversation (its messages and ``active_turn``). Nothing
    else is carried: the server does not know what the client missed."""

    type: Literal["resync"] = "resync"
    conversation_id: UUID | None = None


class ChainStepFrame(BaseModel):
    """A chained turn's next persona is about to answer: a new bubble begins.

    Sent first thing when a turn goes on to another persona after one answered (the
    conversation's router decides, see ``chat_max_personas_per_turn``), whatever the
    Detailed view setting. ``turn_id`` is the NEW step's id - the frames that follow
    (``progress`` "Choosing the next persona…", ``routed``, ``text_chunk``, ``response``)
    carry it, and the previous bubble's frames are over. The client opens a pending bubble
    under the prompt for it; ``chain_done`` takes it away again when the router decides no
    other persona is needed. ``step`` is 1 for the second persona, 2 for the third."""

    type: Literal["chain_step"] = "chain_step"
    turn_id: str | None = None
    step: int
    # The employee's prompt the chain answers (what a Retry names).
    user_message_id: UUID | None = None


class ChainDoneFrame(BaseModel):
    """The router decided no other persona is needed: the pending bubble a ``chain_step``
    opened (still showing "Choosing the next persona…") goes away, and the turn ends."""

    type: Literal["chain_done"] = "chain_done"
    turn_id: str | None = None


class TurnAliveFrame(BaseModel):
    """Server -> client: the turn is still being run.
    The process running a turn sends one on the conversation's channel with every
    heartbeat. A client that follows a turn it did not start and hears nothing
    for longer than ``TURN_SILENCE_REREAD_MS`` re-reads the conversation: the
    process running it died, and the read ends the attempt (Continue / Retry)."""

    type: Literal["turn_alive"] = "turn_alive"
    conversation_id: UUID
    turn_id: str | None = None


ChatFrame = Annotated[
    TraceEventFrame
    | ResponseFrame
    | ErrorFrame
    | NeedsConsentFrame
    | NeedsCredentialFrame
    | RecoveryFrame
    | ProgressFrame
    | ChainStepFrame
    | ChainDoneFrame
    | EnvironmentStatusFrame
    | ToolLiveFrame
    | StreamResetFrame
    | SummarisedFrame
    | ToolLimitPromptFrame
    | UserChoicePromptFrame
    | ToolConfirmPromptFrame
    | ConversationCreatedFrame
    | TurnStateFrame
    | ConversationActivityFrame
    | ConversationSeenFrame
    | ConversationAddedFrame
    | ConversationRenamedFrame
    | ConversationTitleUpdatedFrame
    | ConversationDeletedFrame
    | ResyncFrame
    | TurnAliveFrame,
    Field(discriminator="type"),
]
