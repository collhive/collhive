# Conversation and prompt lifecycle

This page follows a conversation through time: how it starts, what happens
to one prompt from the moment the employee sends it until the answer is on
screen, and how the conversation ends. It is drawn from the code as it
stands (a prompt goes to a persona, which answers with the tools it attaches; a
skill is something the employee invokes).

The [domain model](domain-model.md) answers "what exists and who can reach
what". This page answers "what happens, in which order". It names personas,
skills and security profiles without explaining them again; follow the link
when a term is new.

Five diagrams, from the outside in:

1. [The life of a conversation](#the-life-of-a-conversation)
2. [One prompt, end to end](#one-prompt-end-to-end)
3. [Inside the Supervisor](#inside-the-supervisor)
4. [One tool call](#one-tool-call)
5. [On the wire](#on-the-wire)

In the flowcharts an amber box is a call to a language model (the guard,
routing or persona model) and a dashed pale box is the model's side
of a tool call; in the sequence diagram the amber bands are the same calls.

Then three reference tables:
[which model makes each call](#which-model-makes-each-call),
[how a prompt can end](#how-a-prompt-can-end) and
[what one prompt writes](#what-one-prompt-writes).

## The life of a conversation

```mermaid
stateDiagram-v2
    [*] --> Live: first prompt, with the chosen personas
    [*] --> Live: automation delivery thread, pinned to a persona
    [*] --> NoPersona: delivery thread no persona offers
    [*] --> NoPersona: branched from an automation run
    [*] --> ReadOnly: automation monitoring conversation

    Live --> Live: prompt answered, refused or failed
    Live --> AwaitingClarification: the Supervisor asks a question
    AwaitingClarification --> Live: next prompt, read as the answer
    Live --> NoPersona: every selected persona disconnected, disabled or deleted
    AwaitingClarification --> NoPersona: the same, while a question is open
    NoPersona --> Live: the employee picks personas again
    NoPersona --> AwaitingClarification: the same, with a question still open

    Live --> [*]: deleted by the owner, or by retention
    AwaitingClarification --> [*]: deleted by the owner, or by retention
    NoPersona --> [*]: deleted by the owner, or by retention
    ReadOnly --> [*]: deleted by the owner, or by retention
```

A conversation has no status column. The states above are read from other
rows each time a prompt arrives:

| State | What it is read from | A prompt sent now |
| --- | --- | --- |
| Live | at least one selected persona (`conversation_personas`) is still connected to the owner and enabled | runs |
| AwaitingClarification | `conversations.pending_clarification` holds the original message and the question asked | runs; the Supervisor is given the original message, the question and this answer as one text, and the field is cleared once the prompt is answered (a failed answer keeps it, for its retry) |
| NoPersona | no selected persona is usable, or none was ever selected | refused with `persona_required`; nothing is stored |
| ReadOnly | an automation instance points at it as its monitoring conversation | refused with `persona_required`; nothing is stored, and no re-pick is offered |

**Starting.** An employee's conversation is created by its first prompt.
That frame carries no `conversation_id` and must carry `persona_ids`: one to
twenty of the sender's connected, enabled personas. The selection is
validated before the conversation row is written, so a refused first frame
leaves nothing behind. The selection is stored once and read from the
database on every later prompt; `persona_ids` on a later frame is ignored.

**Title.** After the first exchange succeeds (the conversation holds exactly
two messages and has no title) a background task asks the title model for a
three-to-six-word title, stores it encrypted, and sends a `title_updated`
frame. It runs only when a title model is configured, never blocks the
answer, and fails silently. A conversation whose first prompt failed or
paused never reaches that moment and stays untitled. Automation conversations and branched
conversations get their title when they are created, so this never runs for
them.

**Re-pick.** `PUT /api/conversations/{id}/personas` gives a conversation
in NoPersona a new selection; the rule is in the
[domain model](domain-model.md#conversations-the-selects-in-order-link). A
question left open before the selection was lost is still open afterwards.

**Ending.** The owner can delete one conversation or all of them. When the
workspace sets `conversation_retention_days`, a daily job deletes
conversations whose `last_message_at` is older than that. That timestamp is
set when a user message is stored, not when an answer or an automation
delivery is. So a monitoring conversation stays fresh only while its
automation runs an AI step, which stores the prompt as a user message, and
a delivery thread ages from its creation or from the owner's last reply. In
every case the messages, attachments and persona selection go with the
conversation; the audit rows stay.

A user can be deleted only if they have no audit history, and every prompt
that gets past the checks writes an audit row. Anyone who has chatted can
therefore only be deactivated, which keeps their conversations.

**The connection is not the conversation.** One WebSocket (`/ws/chat`)
carries many prompts across any number of conversations; each frame names
its conversation. Closing the socket ends nothing in the database. The
sender is authenticated when the socket opens and again at the start of
every prompt. One prompt runs at a time per connection: a second chat
frame that arrives while one is running is dropped without a reply.

The frame that carries a prompt has no `type`, or `type: "message"`
(`"prompt"`, the Studio Assistant's frame type, is accepted too). This page
calls it the chat frame.

## One prompt, end to end

Everything in this diagram happens in `backend/api/chat.py::_process_turn`,
with the Supervisor called in the middle.

```mermaid
flowchart TB
    IN(["Chat frame<br/>message, conversation_id or persona_ids,<br/>attachments, skill_id, detailed_view,<br/>retry_of"])
    AUTH{"Sender still<br/>signed in?"}
    VAL{"Message not empty,<br/>ids well formed,<br/>attachments within limits?"}
    MOD{"A model that may answer<br/>reads every attachment type?"}
    NEW{"First prompt of a<br/>new conversation?"}
    SEL{"Every chosen persona<br/>connected and enabled?"}
    CREATE["Create the conversation,<br/>store the selection,<br/>send conversation_created"]
    OWN{"Conversation belongs<br/>to the sender?"}
    LIVE{"A selected persona<br/>still usable?"}
    REFUSE(["error frame<br/>nothing stored, no audit row"])
    RETRY{"retry_of?"}
    LATEST{"It names the sender's<br/>latest user message here,<br/>still unanswered?"}
    REUSE["Read the stored message<br/>and its attachments back,<br/>check their types;<br/>history stops before it"]

    HIST["Load history<br/>newest first, up to the<br/>token cap"]
    STORE["Store the user message<br/>and its attachments, encrypted"]
    CLAR["Fold in a pending clarification<br/>(cleared once the prompt is answered)"]
    SUP[["Supervisor.run<br/>see the next diagram"]]

    OK["Store the answer,<br/>linked to the audit id"]
    ERR["Send error frame,<br/>store the error text as the answer"]
    WAIT["Send needs_consent<br/>or needs_credential"]
    AUDIT["Write the turn's audit row"]
    OUT(["response frame"])
    DONE(["Prompt finished"])

    IN --> AUTH
    AUTH -- no --> CLOSE(["session_expired,<br/>socket closed"])
    AUTH -- yes --> VAL
    VAL -- no --> REFUSE
    VAL -- yes --> MOD
    MOD -- no --> REFUSE
    MOD -- yes --> NEW
    NEW -- yes --> SEL
    SEL -- no --> REFUSE
    SEL -- yes --> CREATE --> HIST
    NEW -- no --> OWN
    OWN -- no --> REFUSE
    OWN -- yes --> LIVE
    LIVE -- no --> REFUSE
    LIVE -- yes --> RETRY
    RETRY -- no --> HIST
    RETRY -- yes --> LATEST
    LATEST -- no --> REFUSE
    LATEST -- yes --> REUSE --> CLAR
    HIST --> STORE --> CLAR --> SUP

    SUP -- "answer, clarifying question<br/>or policy refusal" --> OK
    SUP -- "denial or failure" --> ERR
    SUP -- "a server needs the user's<br/>consent or credential" --> WAIT
    OK --> AUDIT
    ERR --> AUDIT
    WAIT --> AUDIT
    AUDIT -- "answered" --> OUT --> DONE
    AUDIT -- "otherwise" --> DONE

    classDef llm fill:#fde68a,stroke:#b45309,color:#1f2937
    class SUP llm
```

The line that matters is the one between the checks and **Store the user
message**. Every refusal above it leaves no trace of the prompt: no message,
no audit row, and, for a first prompt refused before **Create**, no
conversation. Everything below it is recorded whatever happens next.

The checks, in the order they run:

| Check | Refusal |
| --- | --- |
| message is not empty (not checked for a retry, which reuses the stored text) | `empty_message` |
| `retry_of`, `conversation_id`, `persona_ids` and `skill_id` parse as ids | `invalid_input` |
| a retry names a conversation | `retry_not_allowed` |
| a first prompt selects at least one persona, at most twenty | `persona_required`, `invalid_input` |
| attachments decode; type, size and count are within limits | `invalid_attachment` |
| at least one model that may answer declares every attachment's type — the selected personas' models (an invoked skill's override when it has one) | `model_no_image_support`, `model_no_document_support` |
| first prompt: every chosen persona is connected to the sender and enabled | `invalid_input` |
| later prompt: the conversation exists and belongs to the sender | `not_found` |
| later prompt: a selected persona is still usable | `persona_required` |
| retry: `retry_of` passes `retry_eligibility` — the rule is in [Web chat events](web-chat-events.md#client-to-server-the-chat-frame), the `retry_of` row | `retry_not_allowed` |
| retry: a model that may answer declares every stored attachment's type | `model_no_image_support`, `model_no_document_support` |

Notes on the steps below the line:

- **History is loaded before the message is stored**, so the prompt is not
  in its own history. An ordinary conversation loads its newest messages up to
  `system_config.history_max_tokens`. Each model attempt then keeps as many as
  fit its own model's window (ARCHITECTURE §History window).
  In a conversation that holds automation runs, history starts at the first
  message of the latest run.
- **What does not fit is summarised**. When an answering call
  (not routing, not the guard) drops older messages, they are folded into the
  conversation's rolling summary, which is sent ahead of the kept messages
  instead. A context-too-long error folds the older half in and retries once.
  A summary from an earlier automation run is never sent into a later one.
- **Attachments take two roads.** The persona's run writes the answer, so
  it is given the bytes when its model can read them. Either way it is told
  each file's name and type and a token, `<attachment:0>`, which the backend
  swaps for the real content just before a tool is called.
- **The audit id** is created once per prompt. It is on every trace event,
  every tool-call step, the audit row and the stored answer. The frames of
  the prompt carry the client's own `client_turn_id` back as `turn_id`
  (the audit id when the client sent none). A refusal before the prompt
  is stored carries no `turn_id` (see
  [Web chat events](web-chat-events.md#the-turn_id-rule)).
- **Consent and credential pauses** store no answer. The client opens the
  consent window or the credential form, and once the employee has finished
  it sends the prompt again as a retry, naming the stored message
  (`user_message_id`, on the `needs_consent` / `needs_credential` frame) in
  `retry_of` (so a retry does not duplicate the message or drop its files).
  If the prompt had already dispatched a write before it paused (the pause
  frame's `wrote_tools` is not empty), there is no automatic resend: the turn
  shows "Connected to X. Ask again to continue.", so the write is never
  repeated unwarned.
- **A retry** (`retry_of`) stores no new user message. The stored message's
  text and its stored attachments are read back — never re-uploaded, and in
  upload order (each attachment row of a message gets a strictly increasing
  `created_at`) — and
  the model input is that prompt once. The history stops before the
  message, so a failed attempt's error reply after it never reaches the
  model; it stays stored as the record, and the new answer is stored after
  it. After a reload the conversation reads: the prompt, the error reply
  (marked as an error), the new answer. The persona selection is the
  conversation's; an invoked skill comes from the retry frame's `skill_id`.
  Each attempt writes its own audit row.
- **A pending clarifying question** is folded into the prompt ("The user
  originally asked…") and cleared only once the turn has an answer, so a
  failed answer to it — and that answer's retry — keep the framing.
- **A lost connection** mid-prompt stores no answer; the audit row is still
  written. On reconnect the client re-reads the conversation, and the prompt,
  unanswered, offers ↻ Retry.
- **↻ Retry** re-sends the latest failed prompt by its id
  (`retry_of`), from the latest turn only, after an inline confirm when the
  prompt had already written. A reloaded conversation shows a retried prompt
  once, with each attempt's reply beneath it; whether its latest prompt may
  be retried, and which writes its attempts made, is the server's answer
  (`MessageOut.retry`), by the same rule a `retry_of` is checked with.
- **A failed prompt records its error code** with the attempt (a
  `turn_error` trace row), so a reload offers ↻ Retry only for a failure a
  retry can fix — the same table as the live `error` frame — and re-sends
  the `/` skill the attempt invoked.
- **A prompt that may still be running** elsewhere — no reply and no audit
  row yet, and younger than `CHAT_TURN_MAX_RUNNING_SECONDS` — cannot be
  retried (`retry_not_allowed`); a reload shows it as "still working".

## Inside the Supervisor

`backend/agents/supervisor.py::Supervisor.run`. The Supervisor decides which
persona answers; it calls no tool and never writes the answer itself. Its
model is called only when two or more personas are selected and no skill
was invoked.

```mermaid
flowchart TB
    START(["message, history, attachments,<br/>skill_id if one was invoked"])
    SEL["Read the live selection"]
    ANY{"Any selected<br/>persona usable?"}
    POL{"Chat policy applies<br/>and blocks the message?"}
    INV{"A skill<br/>invoked?"}
    OFFER{"A selected persona<br/>offers it, enabled?"}
    ONE{"How many<br/>selected?"}
    ROUTE{{"Routing call<br/>pick a persona, text only"}}
    CLQ(["Clarifying question"])
    GATE{"The picked persona<br/>still selected and usable?"}
    ROUTED["group_routed:<br/>the persona and why it answers"]
    TOOLS{"Any attached or<br/>skill tool can be offered?"}
    LESS["Tool-less run<br/>one model call, no tools"]
    LOOP["Tool loop<br/>up to 5 tool calls"]
    CAP{"Stopped at<br/>the cap?"}
    SUM["Summary on the<br/>persona's model, streamed"]
    ANS(["Answer:<br/>the persona's own text"])
    BLOCK(["Policy refusal"])
    DENY(["Access denied"])
    NOP(["persona_required"])
    NOSK(["skill_not_invocable"])
    UNR(["Attachment unreadable"])

    START --> SEL --> ANY
    ANY -- no --> NOP
    ANY -- yes --> POL
    POL -- "blocks" --> BLOCK
    POL -- "allows, off,<br/>or guard failed" --> INV
    INV -- yes --> OFFER
    OFFER -- no --> NOSK
    OFFER -- "yes: the first<br/>offering persona" --> ROUTED
    INV -- no --> ONE
    ONE -- "one" --> ROUTED
    ONE -- "two or more" --> ROUTE
    ROUTE -- "clarify" --> CLQ
    ROUTE -- "a persona" --> GATE
    GATE -- no --> DENY
    GATE -- yes --> ROUTED
    ROUTED --> TOOLS
    TOOLS -- no --> LESS
    TOOLS -- yes --> LOOP
    LESS -- "its text" --> ANS
    LESS -- "its model cannot read<br/>the attachment" --> UNR
    LESS -- "personal skill: its note<br/>is blocked by the chat policy" --> BLOCK
    LOOP --> CAP
    CAP -- no --> ANS
    CAP -- yes --> SUM --> ANS

    classDef llm fill:#fde68a,stroke:#b45309,color:#1f2937
    class POL,ROUTE,LESS,LOOP,SUM llm
```

- **The selection is read first**, before the chat policy. The pre-check in
  `_process_turn` normally refuses a conversation with no usable persona;
  this is the backstop for a selection lost between the two reads.
- **Chat policy** screens the message before anything is dispatched, on the
  guard model; without one, on the persona's model when the prompt already
  has one (one selected persona, or an invoked skill — its own model
  override, else its persona's), else on the Supervisor's. It is skipped
  when no policy applies to the user. If the guard model fails, the prompt
  goes ahead.
- **An invoked skill** (the composer's `/` picker; the frame's `skill_id`)
  runs under the first selected persona that offers it, enabled — no
  Supervisor call even with several personas selected. It lasts this one
  prompt.
- **One selected persona** answers with no Supervisor call at all: the
  Supervisor's model is not even needed.
- **Routing** — only with two or more personas — sees the message, the
  history and one line per selected persona (its description). It never
  sees attachment bytes, only a note that files are attached. It can name
  one of the selected personas (a closed list) or ask which; it never
  answers.
- **The gate after routing** reads the selection again, because it can
  change while the routing call runs.
- **The persona's run** registers every tool the persona attaches, plus an
  invoked skill's own tools; the user's security profile and their own
  per-user tool view remove what they deny or cannot see. Consult targets
  are the conversation's other selected personas.
- **A personal skill's note** joins the input only once the skill is known,
  so a tool-less run of a personal skill screens the message and the note
  together before its model call. A block ends the prompt with the policy's
  refusal.
- **The answer is the persona's own text**, streamed as `text_chunk`
  deltas while the model writes it. Each response's text is held back
  until it reaches 120 characters or the response ends, so a short "let
  me look" before a tool call is dropped; a longer preamble is streamed
  and the final `response` frame replaces it. Retry and the backup model
  stay available until the final answer has started streaming (a tool
  round's preamble does not count). **A final answer that fails
  mid-stream is regenerated once, tools-free**: the backend
  sends `stream_reset`, the client discards the partial text, and the
  backup model — else the same model — writes the answer again from the
  calls already made, streaming as normal. No tool runs again. If the
  regeneration fails too, there is no second reset: the turn ends with
  the retryable `answer_interrupted` error, the client keeps the partial
  answer with the error beneath it, and the stored assistant message is
  the error text, never the partial answer.
  No
  synthesis call is made. **The cap:** when the loop stops at five calls
  there is no final text; the persona's model summarises what was done and
  says what was not finished.

## One tool call

`backend/agents/groups/base.py::PersonaSubagent._execute_skill_call`. This
runs for every call the model makes, not once per prompt, and each check
reads its state again on that call. A tool the persona attaches and a tool
an invoked skill declares take the same path with a different access check
(`check_tool_access` / `check_access`); the declared-tool and personal-skill
checks apply to a skill's tools only.

```mermaid
flowchart TB
    CALL(["The model calls a tool"])
    BUD{"Tool budget left?<br/>5 per prompt, shared<br/>with a consulted persona"}
    ACC{"The persona is connected and usable,<br/>attaches the tool or the invoked skill declares it,<br/>and the profile denies neither<br/>the server nor the tool?"}
    CEIL{"In an automation:<br/>tool is read only?"}
    DECL{"A skill's tool:<br/>still declared by the skill?"}
    PERS{"Personal skill: a shared skill<br/>the user reaches still declares it?"}
    SRV{"Server still exists<br/>and is enabled?"}
    CRED{"User's credential<br/>available?"}
    MAN{"Remote server: tool in its manifest?<br/>one refresh if not,<br/>skipped for a local server"}
    SUB["Swap attachment tokens<br/>for the file content"]
    DISP["Dispatch:<br/>API wrapper, local relay,<br/>OAuth server, or plain server"]
    RES{"Tool succeeded?"}
    RETRY{"Error policy allows a retry<br/>and budget is left?"}
    BACK(["Result goes back to the model"])
    FEED(["Cleaned-up error goes back<br/>to the model"])
    STOP(["Loop stops,<br/>answer from what was gathered"])
    END1(["Prompt ends: denied"])
    END2(["Prompt ends: error"])
    PAUSE(["Prompt pauses:<br/>consent or credential"])

    CALL --> BUD
    BUD -- no --> STOP
    BUD -- yes --> ACC
    ACC -- no --> END1
    ACC -- yes --> CEIL
    CEIL -- no --> END1
    CEIL -- "yes, or not<br/>an automation" --> DECL
    DECL -- no --> END1
    DECL -- "yes, or a tool<br/>the persona attaches" --> PERS
    PERS -- no --> END1
    PERS -- "yes, or not<br/>a personal skill" --> SRV
    SRV -- no --> END2
    SRV -- yes --> CRED
    CRED -- no --> PAUSE
    CRED -- yes --> MAN
    MAN -- no --> END2
    MAN -- "yes, or a<br/>local server" --> SUB --> DISP --> RES
    RES -- yes --> BACK
    RES -- no --> RETRY
    RETRY -- yes --> FEED
    RETRY -- no --> END2

    classDef model fill:#fef3c7,stroke:#b45309,stroke-dasharray:4 2,color:#1f2937
    class CALL,BACK,FEED model
```

- **`tool_selected` (a persona's tool) or `skill_selected` (a skill's tool)
  is traced only after the access check allowed the call**, so a refused
  call never puts the tool's or the skill's name on the stream.
- **A denial is never text the model can read.** It ends the prompt. What
  does go back to the model: a tool error, under the workspace's error
  policy and in cleaned-up form; a malformed call (a missing argument, a
  bad attachment token); and a second consult in one prompt.
- **A tool the profile denies, on a disabled server, or missing from the
  user's own view of a per-user server is not offered** to the model in the
  first place. The checks above are what holds if state
  changes mid-prompt.
- **Credentials belong to the user.** The call carries the user's own OAuth
  token or per-user key where the server has one. A missing or expired one
  pauses the prompt; it is not recorded as a failed step. A per-user key is
  looked up before dispatch; an OAuth token is resolved as part of the
  dispatch itself.
- **A server removed or disabled mid-prompt** ends the prompt with
  `internal_error`; `tool_error` is for a call that was dispatched and
  failed.
- **Recorded as the token.** The audit and trace rows keep `<attachment:0>`,
  never the file content.
- **Every tool call that reaches the checks writes one step row**, whether
  it succeeded, failed or was denied. None is written for a consent or
  credential pause, a token refresh that failed for now, a tool still
  missing from the server's manifest after the refresh, or a call rejected
  for a missing argument or an unknown consult target, which never reaches
  the checks.
- **The manifest check** applies to remote servers only. A tool missing
  from the cached manifest triggers one refresh. If it is still absent, the
  prompt ends with `internal_error`; if the refresh itself fails, the call
  goes ahead. A server where each employee uses their own static credential
  is the exception: there is no refresh and the call goes ahead, because
  one employee's view of the server must not replace the tool list
  everyone shares.
- **The automation ceiling** is drawn here because the same code serves
  automation runs. In chat it is always passed. In an automation it applies
  to every tool the run can reach — a skill's declared tool and, for a
  blueprint whose steps run as the offering persona, a tool the persona
  attaches (see [An automation step](#an-automation-step)).

## On the wire

One prompt to a conversation with two selected personas: the Supervisor
picks one, whose run makes one tool call. With one selected persona, or an
invoked skill, the routing call is simply absent. Frames marked
*detailed view* are sent only when the workspace setting and the client's
toggle allow it; the rest are always sent.

```mermaid
sequenceDiagram
    autonumber
    participant C as Chat client
    participant B as Backend
    participant L as Models
    participant T as Tool server

    C->>B: chat frame
    B-->>C: conversation_created (first prompt only)
    rect rgba(245, 158, 11, 0.18)
    B->>L: chat policy check (when one applies)
    end
    rect rgba(245, 158, 11, 0.18)
    B->>L: routing (two or more personas, no skill invoked)
    end
    B-->>C: routed (persona name and icon)
    B-->>C: trace_event group_routed (detailed view)
    rect rgba(245, 158, 11, 0.18)
    B->>L: the persona's tool loop
    L-->>B: call this tool
    end
    B-->>C: trace_event tool_selected, rbac_check, identity_proxied, tool_called (detailed view)
    B->>T: tool call, as the user
    T-->>B: result
    B-->>C: trace_event tool_result (detailed view)
    rect rgba(245, 158, 11, 0.18)
    B->>L: tool result
    L-->>B: the answer
    end
    B-->>C: text_chunk (the persona's answer, as it is written)
    B-->>C: tool_image (when the tool returned images)
    B-->>C: response
    B-->>C: title_updated (after the first exchange)
```

Every frame in both directions, field by field, with the error codes, the
`turn_id` rule and one diagram per scenario, is in
[Web chat events](web-chat-events.md).

## Which model makes each call

| Call | Model | Given | Streamed |
| --- | --- | --- | --- |
| Chat policy check | guard model; else the persona's (one selected persona) or the invoked skill's; else the Supervisor's (two or more personas) | the message and the policy | no |
| Routing — only with two or more selected personas and no invoked skill | Supervisor's | message, history (fitted per attempt), one line per selected persona, a note about attachments | no |
| The persona's run (tool loop) | an invoked skill's override, else the persona's | persona prompt, the invoked skill's instructions, tool rules; message, history (fitted per attempt to the called model's window, with the rolling summary of what did not fit), attachment names and tokens, and the attachment bytes when the model reads them | the final answer only, as it is written |
| Tool-less run | an invoked skill's override, else the persona's | persona prompt, the invoked skill's instructions, tool-less rules; message, history (fitted per attempt), attachment bytes | yes |
| Personal skill note check | guard model, else the run's own | the message and the employee's note | no |
| Consulted persona | the consulted persona's | the question only, no history | no |
| Step-limit summary | the persona's (or the consulted persona's, inside a consult) | the message, the calls made, failed attempts | yes (never for a consult) |
| Title | title model | the first message and the first answer, 500 characters each | no |
| Conversation summary — only when an answering call drops older messages | the "Conversation summary" list, else the answering persona's | the current summary and the dropped messages, in up to 4 batches | no |

With one selected persona, or an invoked skill, **no Supervisor call is
made**: the persona's model is the only one — it also runs the chat policy
check unless a separate guard model is set. The premium model never writes the answer. Routing falls
back to the workspace's backup model, and a persona's run to its persona's
backup model, once each, when the first model fails. A backup that cannot
read the prompt's attachments is never sent them. An answer that fails
after part of it was shown is written again once, tools-free, on the
backup (else the same model) — never by re-running the tool loop. The chat
policy check has no backup: if it fails, the prompt goes ahead.

## How a prompt can end

| Outcome | Frame to the client | Stored as the answer | Audit status |
| --- | --- | --- | --- |
| Answered | `response` | the answer | `success` |
| Clarifying question | `response` with `clarification: true` | the question | `clarification_requested` |
| Blocked by chat policy | `response` | the policy's refusal message | `policy_blocked` |
| The persona's access to the tool lost mid-prompt, or the picked persona dropped out after routing | `error` `rbac_denied` | "Access denied" | `rbac_denied` |
| The invoked skill is offered by no selected persona | `error` `skill_not_invocable` | the error text | `error` |
| The answering model cannot read the attachment (a tool-less run) | `error` `model_no_image_support` / `model_no_document_support` | the error text | `error` |
| Security profile denies the tool | `error` `profile_denied` | the profile refusal text | `rbac_denied` |
| Tool no longer declared by the skill | `error` `undeclared_tool` | the error text | `error` |
| Selection lost between the two reads | `error` `persona_required` | the error text | `error` |
| Invoked skill disabled or no longer offered between the check and the run | `error` `no_skills` | the error text | `error` |
| Routing named no selected persona | `error` `routing_error` | the error text | `error` |
| Model unavailable after retry and backup | `error` `llm_transient` | the error text | `error` |
| Every model ran out of output room (one retry each, then the backups) | `error` `model_output_limit` | the error text | `error` |
| Every model kept answering in an unusable form until its output retries ran out (one retry each, then the backups) | `error` `model_output_retries` | the error text | `error` |
| The answer failed mid-stream and was regenerated | `stream_reset`, then `response` | the regenerated answer | `success` |
| The answer failed mid-stream, and its regeneration failed too | `stream_reset`, then `error` `answer_interrupted` | the error text | `error` |
| The model's content filter stopped the answer (never regenerated) | `error` `content_filtered` | the error text | `error` |
| Backup model cannot read the attachment | `error` `fallback_no_attachment_support` | the error text | `error` |
| Tool call failed and was not retried | `error` `tool_error` | the error text | `error` |
| Token refresh failed for now | `error` `oauth_transient_error` | the error text | `error` |
| Consent needed | `needs_consent` | nothing | `error` |
| Consent needed, but the consent link could not be started | `error` `oauth_consent_error` | the error text | `error` |
| Consent needed for a server that no longer exists | `error` `oauth_server_not_found` | "OAuth server not found" | `error` |
| Credential needed | `needs_credential` | nothing | `error` |
| Connection lost mid-prompt (the client offers ↻ Retry after reconnecting) | none | nothing | `error` |
| Anything else (incl. a mid-answer failure that is not the model's) | `error` `internal_error` | "An internal error occurred" | `error` |

A stored error answer is what makes a failed prompt survive a reload: the
conversation shows the same error text again, marked as an error from the
audit status.

Whether each code may be retried, and the three retry fields every in-turn
`error` frame and both pause frames carry (`retryable`, `wrote_tools`,
`user_message_id`), are in
[Web chat events](web-chat-events.md#error). A prompt's closing frame is
sent only after its error reply is stored and its audit row scheduled.

## What one prompt writes

| Row | When | How many |
| --- | --- | --- |
| `conversations`, `conversation_personas` | first prompt only, before the message | one conversation, one row per selected persona |
| `messages` (user) | after the checks, before any model call | one |
| `message_attachments` (user's files) | with the user message | one per file; content encrypted, stored in the blob store |
| `audit_trace_events` | as each event happens | one per event |
| `audit_tool_call_steps` | as each tool call is attempted | one per attempt |
| `messages` (assistant) | after the Supervisor returns or fails | one, or none for a pause or a lost connection |
| `message_attachments` (tool images) | with the answer | one per image in the last successful tool call's result |
| `audit_tool_calls` | last, whatever happened | one |
| `conversations.title` | after the first exchange, in the background | once |

Message text, titles and attachments are encrypted under a key derived for
the owner. Trace, step and audit rows are written by background tasks on
their own database sessions, so a rolled-back prompt does not lose them.

## An automation step

An automation's AI step is not a chat prompt: there is no socket, no
selection and no Supervisor pick. Every step runs as a persona — "persona P
invokes skill S", the run an employee gets from `/` in chat (the only
shape) — as the instance's owner, under the
read-only ceiling, after the chat policy check of the rendered prompt.

| | An admin blueprint | An employee's own automation |
| --- | --- | --- |
| Persona | the one through which the owner reaches the blueprint: the first, in their picker order, that offers it among their connected, usable personas — resolved once, before the first step | per step: the first of the owner's connected, usable personas that offers the step's skill (a `free_prompt` step: their first persona) |
| Checked before any model call | that persona offers every pinned skill — else the run is refused (`persona_does_not_offer_skill`, the instance goes to `error`, the owner told the persona) | a connected persona offers the skill (a `free_prompt` step: the owner has a persona) — else the instance goes to `error` |
| A `library_skill` step | P's attached tools plus S's declared tools, P's prompt plus S's instructions | the same |
| A `free_prompt` step | a persona turn: P's attached tools, prompt and model | the same |
| Who writes the step's output | P's model (S's override when set) — its own final text | the same |

The Supervisor's model is called only for the chat policy check when a
policy applies (the guard model, else the Supervisor's). When the tool loop
is cut off at the call limit, the partial result is summarised on the
persona's model, as in chat. The output is stored as an assistant message
in the monitoring conversation and passed on to the delivery step.

A blueprint whose persona does not offer a step's skill (migration 0118
switched every blueprint to this run shape without a check) is refused at
run start; the admin blueprint list and the composer mark it "Needs
attention", naming the persona, the step and the skill.

## Where to read the code

| Part | File |
| --- | --- |
| Socket, authentication, the prompt's steps, frames | `backend/api/chat.py` |
| Frame classification, one prompt at a time, relay replies | `backend/api/ws_router.py` |
| Selection checks and re-pick | `backend/services/_conversations_personas.py`, `backend/services/conversations.py` |
| History, storing messages and attachments | `backend/services/_conversations_persistence.py` |
| Chat policy | `backend/agents/chat_policy.py` |
| The dispatch: persona pick, routing, invocation, relaying the answer | `backend/agents/supervisor.py` |
| The persona's run: tool loop, tool-less run, per-call checks, consult | `backend/agents/groups/base.py` |
| An automation step: the run persona, the pair check, the dispatch | `backend/automations/graph_runner.py`, `backend/automations/ai_step_dispatch.py` |
| Access checks (`check_tool_access`, `check_access`), attached tools | `backend/rbac/enforce.py` |
| Title | `backend/services/_conversations_title_generator.py` |
| Audit and trace writers | `backend/telemetry/writer.py`, `backend/services/audit.py` |
| Retention | `backend/conversations/reaper.py` |
| Client side of the frames, the invoked skill | `packages/chat-core/src/useChatEngine.ts`, `packages/chat-core/src/skillInvocation.ts` |

The rules behind each step are in [ARCHITECTURE.md](../../ARCHITECTURE.md):
"The Supervisor", "Required persona selection", "Multi-step Subagent
Execution", "Tool-error policy", "Conversation Persistence" and
"Transparency & Detailed View".
