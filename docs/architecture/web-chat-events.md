# Web chat events: one conversation, both directions

This page lists every message exchanged between the employee web chat and
the backend for **one conversation**: the HTTP calls that open it, the
WebSocket and its lifetime, every frame in both directions at field level,
in the order they happen, and what the UI does with each one. It is the
canonical description of the web chat's wire protocol. It is
drawn from the code. Each claim cites the file and line, or the symbol, it
comes from. Where another document disagrees, the code wins.

The web chat is `apps/web`, which renders `packages/chat-ui` over the engine
in `packages/chat-core` and the transport in `packages/api-client`. The
[conversation lifecycle](conversation-lifecycle.md) says what the backend
does with a prompt (checks, the Supervisor's pick, tool calls, what is
stored). This page says what crosses the wire while that happens.

**Out of scope**, each covered elsewhere:

- **Desktop-only frames** (`relay_announce`, `local_dispatch_request`,
  `local_dispatch_result`). The Electron app runs local MCP tools over the
  same socket; a `local_dispatch_request` names the server by `server_id`
  (plus `server_display_name`, a label only). A frame without `server_id` is answered `protocol_mismatch` and never run. See ARCHITECTURE.md "Local MCP Relay" and
  `backend/api/ws_router.py`. The web adapter has no `onLocalDispatch`, so
  web never sends `relay_announce` (`packages/chat-core/src/useChatEngine.ts:483`).
- **Mobile** (`apps/mobile`). It drives the same chat-core engine with its
  own React Native rendering. See UX.md "Chat — model recovery and ↻ Retry
 ", **Mobile**.
- **The admin portal and the Studio Assistant socket** (`/ws/admin/agent`,
  `backend/api/admin/agent_ws.py`). See ARCHITECTURE.md "Studio Assistant". Its client sends the bearer token as the first frame, `{"type":"auth","token":"…"}`, in the same way as above (no cookie, no CSRF).
- **The sidebar and the conversation list**: listing, pinning, deleting,
  the Workforce panel (`packages/chat-ui/src/components/ConversationsSidebar.tsx`,
  `packages/chat-core/src/useConversations.ts`).
- **Automations**, including their monitoring and delivery threads. See
  ARCHITECTURE.md "Automations".

## Contents

1. [Opening a conversation](#opening-a-conversation): the HTTP calls
2. [The WebSocket](#the-websocket): connect, auth, close, reconnect, one turn at a time
3. [Client to server: the chat frame](#client-to-server-the-chat-frame)
4. [Server to client frames](#server-to-client-frames)
5. [Detached turns](#detached-turns): `watch`, `stop`, `turn_state`, the stopped reason; [the bus](#the-bus): `resync`, `text_chunk.offset`
6. [The user channel](#the-user-channel): sidebar dots, the seen marker, sidebar sync
7. [Scenarios](#scenarios): one sequence diagram each
8. [The state of one turn](#the-state-of-one-turn)
9. [Where to read the code](#where-to-read-the-code)

## Opening a conversation

`apps/web/src/proxy.ts` sends a browser with no session cookie
(`collhive_web_session`) to
`/login` before any page renders. Every call below therefore has a session.

```mermaid
sequenceDiagram
    autonumber
    participant N as Next.js server
    participant C as Web chat
    participant B as Backend

    N->>B: GET /api/tenant/config
    B-->>N: display name and welcome message for the first paint
    Note over C: useChatEngine init creates the HTTP client
    par list hooks start once the client exists
        C->>B: GET /api/conversations?limit=50
        C->>B: GET /api/personas
        C->>B: GET /api/skills
        C->>B: the sidebar's other lists
    and engine init
        C->>B: GET /api/tenant/config
        C->>B: GET /api/auth/web/me
    end
    C->>B: WebSocket /ws/chat?csrf=token
    Note over C: the device's remembered conversation is reopened, else the most recent
    C->>B: GET /api/conversations/id
    B-->>C: ConversationDetail, then the turns are rebuilt
```

| Call | Sent by | What the chat takes from it |
| --- | --- | --- |
| `GET /api/tenant/config` (server side) | `apps/web/src/lib/branding.ts::loadBranding`, from `apps/web/src/app/page.tsx` | `app_display_name` and `welcome_message` for the first render, before the client runs |
| `GET /api/tenant/config` (no auth) | `useChatEngine.ts:919-921` (`createClient().getTenantConfig`, `packages/api-client/src/index.ts:169`) | `detailed_view_mode` sets whether the Detailed view toggle shows and its starting value (`resolveDetailedView`, `useChatEngine.ts:38-44`; the toggle shows only for `default_on`/`default_off`, `useChatEngine.ts:1383`). Also `app_display_name`, `welcome_message`, `support_email` (`useChatEngine.ts:934-942`). A 426 asks the adapter to force an update (`useChatEngine.ts:926-932`) |
| `GET /api/auth/web/me` | `useChatEngine.ts:921`. Web has no bearer token (`apps/web/src/adapter.ts:31-34`), so the engine calls `getWebMe`, not `getMe` (`index.ts:178-180`) | `MeResponse` (`backend/api/me.py::MeResponse`, served by `backend/api/auth_web.py:339`). `can_debug` decides whether the DEBUG switch shows (`ChatScreen.tsx:761`) and whether a frame may ask for debug (`useChatEngine.ts:945`). `display_name` and `email` go to the user badge |
| `GET /api/personas` | `packages/chat-core/src/usePersonas.ts:28` | `EmployeePersona[]` (`backend/api/employee.py:62`): the persona picker for a new conversation, and the `/` picker's persona rows. With exactly one persona, a new conversation starts with it selected (`personaSelection.ts::defaultPersonaSelection`, `ChatScreen.tsx:385-389`) |
| `GET /api/skills` | `packages/chat-core/src/useSkills.ts:38` | `SkillResponse[]` (`backend/api/employee.py:46`). `persona_ids` and `tools` build the `/` picker: the skills offered by the conversation's selected personas, each under the first selected persona that offers it (`skillInvocation.ts::invocableSkills`, `ChatScreen.tsx:426-439`) |
| `GET /api/conversations?limit=50` | `packages/chat-core/src/useConversations.ts:27` | The sidebar list (out of scope). On first load the device's remembered conversation is reopened, else the most recent (`useLastConversation` in `@collhive/chat-core`) |
| `GET /api/conversations/{id}` | `packages/chat-core/src/useConversation.ts:26-37` | `ConversationDetail` (`backend/schemas/conversations.py:156`). `messages` are rebuilt into turns (`buildHydratedTurns`, below). `personas` (chips with `available`) and `is_monitoring` decide whether the composer accepts a message (`ChatScreen.tsx:400-418`). A conversation already read this session paints from the in-memory cache first, and this full read then runs in the background with Send held (ARCHITECTURE §"The in-session conversation cache"). `draft` is the conversation's saved draft, `{text, updated_at}` or null, shown as the composer's dashed pill (`PUT` / `DELETE /api/conversations/{id}/draft`, and a send deletes it server-side). A successful save clears the composer (the text is the draft; clicking the pill loads it back) and a discard shows "Draft discarded · Undo" for `DRAFT_UNDO_SECONDS` (8) in the pill's place, per conversation, Undo being a `PUT` of the discarded text. Not fetched for a conversation this session created until the user switches to another one, so the live turns are never replaced (`conversationCreatedRef`, `ChatScreen.tsx:117-139`, `166-169`, `216-241`) |
| `GET /api/conversations/prompt-history` | `usePromptHistory` / `usePromptHistorySearch` (`packages/chat-core/src`) | `PromptHistoryOut`: the caller's own earlier prompts under the selected persona ids, newest first, each with the skill the turn invoked. Fetched when an ↑ walk starts and while the Ctrl/Cmd+K list is open; never on the chat socket |
| `PUT /api/conversations/{id}/personas` | `usePersonaRepick` (`index.ts:224`) | Only for a conversation with no persona the caller can still reach: the new selection, then a re-read of the detail (`ChatScreen.tsx:180-183`) |

### Rebuilding turns from stored messages

`buildHydratedTurns` (`useChatEngine.ts:234-285`) turns `MessageOut[]` into
`Turn[]`. Each turn pairs a user message with its first reply. Later replies
to the same interactive prompt (a failed attempt's error reply, then a
retry's answer) become `isRetry` turns under it (`useChatEngine.ts:254-262`).
A message whose stored text cannot be read arrives with `unreadable: true` and
empty `content`; it sets `Turn.userUnreadable` or
`Turn.responseUnreadable`, and the bubble shows "This message can't be read."
in its place.
From each reply's `trace_events` (every stored event, whatever the Detailed
view setting: `backend/services/conversations.py:250-268`) it rebuilds:

- each trace row's `ts`, from the stored row's `timestamp`;
- the persona pill, from `group_routed`;
- the handoff divider, from `persona_consulted`;
- the invoked skill, from `group_routed` with `reason: skill_invoked`;
- the recovery note, from the last `llm_retrying` or `llm_fallback`, and the
  backup's name from the last `llm_fallback` (`to_model_display_name`, else
  `to_model`; shown only while details are shown);
- the regeneration note, from `llm_stream_regenerated`.

A reloaded `llm_step_models` row comes back without its `usage` (token counts reach a client only live, on a DEBUG turn; the stored row keeps
them for the admin audit trace).

These are read in `hydratedTurn`, `useChatEngine.ts:131-225`.

The `MessageOut` fields the chat reads (`backend/schemas/conversations.py:45-61`):

| Field | Type | Use |
| --- | --- | --- |
| `id` | UUID | the stored message's id. On the latest user message it becomes `Turn.userMessageId`, which a ↻ Retry names in `retry_of` (`useChatEngine.ts:203`) |
| `sequence` | int | the turn's key (`history-<sequence>`) |
| `created_at` | datetime | `Turn.createdAt`, the run divider's label (`useChatEngine.ts:202`) |
| `role` | `user` / `assistant` | pairing |
| `content` | str | the prompt, the answer, or the stored error text |
| `trace_events` | `TraceEventOut[]` | as above; each event's `ts` is the row's own instant, which the client puts on the rebuilt `trace_event` frame. LLM debug payloads are never stored (`backend/telemetry/writer.py`; the Studio Assistant's `agent_ws.py` leaves them out of its stored trace too). A row stored before that may still hold old-shape payloads: it renders as before, the new view showing what those fields have (system prompt, message) and leaving the rest empty |
| `is_error` | bool | the reply's audit status is `error` or `rbac_denied` (`backend/services/conversations.py:274-276`). The turn shows the text as its error line |
| `is_clarification` | bool | the reply is a clarifying question |
| `images` | `MessageImageOut[]` | the user's attachments, or a reply's tool images, as base64 |
| `files` | `MessageFileOut[]` | files not inlined above: on the user message they become `Turn.userFiles` (the employee's sandbox-only uploads, `origin: upload`); on the reply, `Turn.files` (files the environment delivered, `origin: sandbox_output`; `useChatEngine.ts::toTurnFiles`). Both render as download chips |
| `automation_run_id` | UUID or null | automation run grouping (out of scope) |
| `run_retry` | object or null | set on a **failed automation run's last message in its own delivery thread**, for the run's owner, null elsewhere: `{automation_id, run_id, can_retry, can_continue, wrote, wrote_tools}` (`MessageRunRetryOut`). The server decides: ↻ Retry / Continue of that run are called over REST (`POST /api/automations/{automation_id}/runs/{run_id}/retry` / `.../continue`), not the chat socket. Becomes `Turn.runRetry`; no stream frame carries it |
| `suggested_prompt` | string or null | the next message the answer's turn suggested (`suggest_next_prompt`), decrypted; set on the conversation's LATEST message only, so sending anything makes it stale. Becomes `Turn.suggestedPrompt` (`useChatEngine.ts::buildHydratedTurns`) |
| `save_as_suggestion` | `{kind: skill \| automation, request}` or null | the "Save as a skill" / "Automate this" chip the answer's turn offered (`suggest_save_as`), decrypted; set on the conversation's LATEST message only. Becomes `Turn.saveAsSuggestion` (`useChatEngine.ts::buildHydratedTurns`). Cleared by `PATCH /api/conversations/{cid}/messages/{mid}` `{dismiss_save_as_suggestion: true}` |
| `user_choices` | `UserChoiceOut[]` | the questions the built-in `ask_user` tool put to the employee during this answer's turn and how each ended (migration `0168`): `{question, options: [{label, description}], multiple, allow_other, outcome: answered \| skipped \| expired, answer: [labels], other_text}`; empty almost always. Stored encrypted with the answer (`messages.user_choices`). Becomes `Turn.userChoices` (`useChatEngine.ts::buildHydratedTurns`): the collapsed "You chose: …" / "No answer, skipped" cards under the answer |
| `cut_off` | bool | the answer ended on the model's output limit after some text and was kept as the partial text (migration `0150`). Becomes `Turn.cutOff` (`useChatEngine.ts::hydratedTurn`) and `Turn.messageId` (this row's `id`), which a Continue names in `continue_of`. The note shows on every cut-off answer; Continue and ↻ Retry only on the latest turn. On a cut-off latest reply, `retry.allowed` is true while the prompt may be re-run, and the turn stays `done` with its text (it is not turned into an error) |
| `cut_off_reason` | `length` or `context_window`, only on a `cut_off` row (`MessageOut.cut_off_reason`). Becomes `Turn.cutOffReason`; `context_window` gets no Continue (see the `response` frame) |
| `retry` | `MessageRetryOut` or null | set on the conversation's latest user message only (`backend/services/conversations.py:360-370`) |

`MessageRetryOut` (`backend/schemas/conversations.py:25-42`) is the
server's retry decision, made by `retry_eligibility`, the same rule that
`retry_of` is enforced with. The client only renders it
(`useChatEngine.ts:265-283`):

| Field | Type | Effect on the latest prompt's last turn |
| --- | --- | --- |
| `allowed` | bool | true: the turn becomes `status: "error"` with `retryable: true` and ↻ Retry. Its text is the stored error, or "No answer was received for this message." when there is no reply (`NO_REPLY_DETAIL`, `useChatEngine.ts:116`) |
| `running` | bool | the attempt is running (a fresh heartbeat on an attempt that has not ended; the same rule as retry eligibility). No Retry while true. With no heartbeat (a prompt), the old "Still working on this — reload to check." |
| `heartbeat_age_ms` | int or null | server-computed age of the running attempt's last heartbeat → `Turn.lastSeenAlive` (`chat-core/src/lastSeenAlive.ts`), shown by `LastSeenAliveLine` on a turn this client is not streaming. Null once the attempt has ended, or with no heartbeat |
| `can_continue` | bool | the prompt's latest attempt failed with a retryable code after at least one tool call and its calls are stored (`messages.resume_state`) → `Turn.canResume`, so the failed turn shows **Continue** before ↻ Retry (`retry.ts::canResumeTurn`). False for a prompt that made no tool call, one whose set was cleared by a later answer, and while `running` |
| `wrote_tools` | `string[]` or null | the Retry warning's list. `null` asks the generic "This turn may already have run tools — retry anyway?" (`RetryControl.tsx:83-85`) |
| `skill_id` | UUID or null | the `/` skill a ↻ Retry re-sends |

## The WebSocket

### Connect and authentication

| | |
| --- | --- |
| URL | `ws(s)://<workspace>/ws/chat?csrf=<token>`. The workspace is `NEXT_PUBLIC_BACKEND_URL`, else the page's origin (`apps/web/src/adapter.ts:119-124`). The scheme is swapped `http`→`ws` and `https`→`wss` (`packages/api-client/src/chat.ts:16-27`) |
| Auth | The browser sends the session cookie with the upgrade. `?csrf=` is the non-HttpOnly `collhive_csrf` cookie's value (`adapter.ts:135-143`), read again on every connect. The backend reads `collhive_web_session` (or the legacy name) and checks the CSRF value against the session row (`backend/api/chat.py:1181-1190`, `backend/auth/session.py::validate_ws_session`). There is no token in the URL: a bearer client (the parked native apps, `connectChat` with `getToken()`) sends `{"type":"auth","token":"…"}` as its FIRST frame, the server reads it (within `WS_AUTH_FRAME_TIMEOUT_SECONDS`, as a text frame of at most `WS_AUTH_FRAME_MAX_BYTES`) before anything else and runs the same ladder (dev bypass, session token, IdP JWT); a missing, wrong or late frame closes the socket with **4001** "Unauthorized". The old `?token=` query form is deprecated: still accepted for now, to be removed in a later release; every log redacts a `token=` value either way (`backend/telemetry/logging.py::TokenRedactionFilter`). There is no `?debug=` either (`chat.ts:26`) |
| Accept | The socket is accepted first and then authenticated (`chat.py:183-203`). A failure closes it with **4001** "Unauthorized" and sends no frame |
| Per turn | Every turn opens a fresh database session and authenticates again (`chat.py:223-240`). This also renews the cookie session's 12-hour idle window (`session.py::load_and_renew_session`). If that fails, the backend sends one `error` frame with `code: "session_expired"` and no `turn_id`, then closes with **4001** "Session expired" (`chat.py:229-237`) |

HTTP calls send the same cookie (`credentials: "include"`) with an
`X-CollHive-Csrf` header and `X-CollHive-App-Version: web-latest`
(`packages/api-client/src/http.ts:44-68`, `adapter.ts:36-38`). The version
middleware lets `web-latest` through (`backend/middleware/version.py:68`).
An HTTP 401 on a request that sent credentials signs the user out (`packages/api-client/src/http.ts:80-84`, `useChatEngine.ts:912-914`).

### Close, reconnect and the status dot

`wsStatus` is `connecting`, `open`, `closed` or `error`
(`useChatEngine.ts:323`). The dot in the header is green when `open`, amber
when `connecting`, red otherwise (`ChatScreen.tsx:866-881`). Sending needs
`open`, no pending turn and enabled input (`canSend`, `useChatEngine.ts:1384`).

| Close code | Cause | Client behaviour (`useChatEngine.ts:427-503`) |
| --- | --- | --- |
| 1001, 1006, 1011 | the transport dropped | Reconnects after 1, 2, 4, 8 and 16 s. After five failed attempts: `closed` and the banner "Disconnected. Could not reconnect automatically." with a **Reconnect** button (`manualReconnect`, `ChatScreen.tsx:1062-1109`) |
| 4001 | auth failed at connect, or `session_expired` on a turn | No reconnect. Banner "Session expired. Please sign in again." |
| 4000 | a frame that was not JSON (`backend/api/ws_router.py:255-262`) | No reconnect. Banner "Disconnected." |
| 1003 | | The client maps it to "App update required. Please refresh the page." with no reconnect, but `/ws/chat` never closes with 1003 |
| any other | | No reconnect. Banner "Disconnected." |

A socket `error` event sets `wsStatus: "error"` and the banner "Connection
error. Try signing out and back in." (`useChatEngine.ts:504-506`,
`ChatScreen.tsx:1079-1080`). The browser follows it with a `close`, usually
1006, which switches the status to `connecting` for the reconnect, so the
banner only flashes unless the reconnects run out.

**Reconnect re-read.** On every open after the first, the
engine re-reads the open conversation (`refetchOpenConversation`,
`useChatEngine.ts`) and sends `watch` for it. **a turn in
flight when the socket dropped is not cancelled**: it runs on to its end on
the server and stores its answer or error, whoever is watching (see
[Detached turns](#detached-turns)). The re-read carries
`ConversationDetail.active_turn` when the turn is still queued or running on
this server, and the engine then makes the turn live again and follows it. A
turn that already ended shows its stored answer or error. A turn whose process
died (a deploy, a crash) shows its prompt as unanswered, with ↻ Retry and, when
a checkpoint was kept, Continue.

The re-read has a guard: `sendCountRef` (`useChatEngine.ts:364`) counts
every send. If a send happened while the re-read was in flight, or the
conversation changed, the result is dropped (`useChatEngine.ts:445-453`).
It never replaces a live turn. When the re-read is applied, it also clears
the turn in flight and re-enables input (`useChatEngine.ts:454-456`). If it
fails, the screen stays as it was.

### One turn at a time

One connection carries many turns, but only one runs at a time **per
conversation**. `FrameRouter` (`backend/api/ws_router.py`) owns the read loop.
It hands each chat frame to the **turn runner**
(`backend/turns/`), which runs the turn as a task of the process, not of the
connection, so the loop stays free for reply frames and a disconnect cancels
nothing. A chat frame for a conversation that already has a turn queued or
running is refused with `error` `turn_in_progress` (nothing stored); during
shutdown it is refused with `server_restarting`. (The Studio Assistant's socket
keeps the old model: one task per connection, a second frame dropped, a
disconnect cancels it.)

The web client never sends one. A turn in `pending`, `needs_consent` or
`needs_credential` disables sending (`pending`, `useChatEngine.ts`); while a
turn is `pending` the composer shows Stop in Send's place.

A turn task that raises an unhandled exception gets a bare frame, now from the
runner: `{"type": "error", "code": "internal_error", "detail": …}`. It has no
`retryable`, `wrote_tools`, `user_message_id` or `turn_id`. The client reads the missing `retryable` as
false (`useChatEngine.ts:866-870`). A crash after the prompt was stored
(between `chat.py:560` and the turn's guarded block at `chat.py:709`)
leaves that prompt stored with no reply and no `user_message_id` on the
frame. That crash writes no audit row, so `retry_eligibility` treats the
attempt as possibly still running (`_conversations_persistence.py:508-512`):
a reload shows it as still running ("Still working on this — reload to
check.") and offers ↻ Retry once `CHAT_TURN_MAX_RUNNING_SECONDS` (1800 s)
has passed.

### Frame order

Two kinds of server frame travel differently:

- **Awaited frames** go out in code order: `conversation_created`,
  `text_chunk`, `stream_reset`, `tool_image`, `response`, and the closing
  `error` / `needs_consent` / `needs_credential`.
- **`title_updated`** comes from its own background task, started after
  the answer is stored (`chat.py:750-752`), so it can arrive before or
  after `response`.
- **Trace-derived frames** (`trace_event`, `routed`, `consult`, `recovery`)
  are sent by a background task scheduled when the event is written
  (`backend/telemetry/writer.py:219-221`). They usually arrive in order, but
  can land just after a later awaited frame. `backend/agents/llm.py:61-64`
  gives this as the reason `stream_reset` is awaited and not trace-derived.

The client is built for this. It attaches the four trace-derived frames to
the turn in flight, or to the last turn once that has ended
(`lastTurnIdRef`, `useChatEngine.ts:345-348` and `679-769`), before its
turn-id guard.

## Client to server: the chat frame

The web client sends one turn frame, the chat frame, and two reply frames,
`tool_limit_reply` — the answer to a [`tool_limit_prompt`](#tool_limit_prompt)
 — and `user_choice_reply` — the answer to a
[`user_choice_prompt`](#user_choice_prompt), both sent with
`ChatConnection.sendRaw` and never starting a turn.
The chat frame is built by
`ChatConnection.send` (`packages/api-client/src/chat.ts:41-71`) and modelled
by `ChatIncomingMessage` (`backend/api/schemas/chat.py:16-60`). The frame has
no `type` field. `FrameRouter` treats a frame without one as a chat turn
(`ws_router.py:273-276`). `_process_turn` reads the raw dict
(`chat.py:266`), so the model documents the shape but does not validate it.

| Field | Type | Sent when | Effect |
| --- | --- | --- | --- |
| `message` | string | always. On a retry it is the prompt's text again, which the server ignores | The prompt, trimmed (`chat.py:300`). Empty with no `retry_of` is refused (`empty_message`). The composer allows an attachments-only send and sends `""` (`useChatEngine.ts:1117-1127`). The server currently refuses it with `empty_message`, a known bug |
| `detailed_view` | bool | always: the toggle's current value | Asks for `trace_event` frames. `locked_on` and `locked_off` override it (`chat.py::_should_stream`, `chat.py:1195-1200`). Also stored with a consent request (`chat.py:890-893`) |
| `conversation_id` | UUID | every turn after the first (`chat.ts:52`) | Loads the conversation as its owner. If it is not found: `not_found`. If no selected persona can be reached: `persona_required` (`chat.py:499-525`). If absent, the turn creates a conversation |
| `persona_ids` | UUID[] | first turn only, when the picker has a selection (`chat.ts:57-59`) | Read only when `conversation_id` is absent (`chat.py:332-361`). Empty: `persona_required`. More than `MAX_CONVERSATION_PERSONAS` (20): `invalid_input`. Each id must be a persona the user is connected to and that is enabled, else `invalid_input` (`chat.py:466-474`). Ignored on later turns |
| `attachment_ids` | UUID[] | whenever the composer has files: every client uploads each file at attach time through `POST /api/conversations[/{id}]/attachments` and sends only the ids. Never on a retry | Binds the caller's own pending uploads to the user message. Atomic; at most 5, no duplicates. The only way files reach a turn |
| `attachments` | (retired) | never: the inline base64 path was removed | A frame carrying a non-empty `attachments` is refused before the turn: `invalid_input`, "This app sends attachments the old way; please update the app." (`INLINE_ATTACHMENTS_RETIRED_DETAIL`), on a retry too. Not a field of `ChatIncomingMessage` |
| `skill_id` | UUID | when the `/` picker set a skill for this turn, and on a retry of a turn that had one (`chat.ts:61`) | Runs this turn under the first selected persona offering the skill, with no routing call. Otherwise `skill_not_invocable` (`backend/agents/supervisor.py:403-411`). A malformed id: `invalid_input` (`chat.py:367-376`) |
| `client_turn_id` | string, at most 64 | every send: the turn id the client just created (`useChatEngine.ts:1181`, `1111`, `1235`) | Echoed as `turn_id` on the turn's frames. Anything but `[A-Za-z0-9_-]{1,64}` is ignored, and the audit id is echoed instead (`chat.py:382-387`, `chat.py:164`) |
| `debug` | bool | only when true: the user holds `can_debug` and the DEBUG switch is on (`wantsDebug`, `useChatEngine.ts:405-407`, `chat.ts:66`) | Opens the debug payloads for this turn only if the user's fresh row has the debug grant (`chat.py:449-457`, `backend/services/debug_gate.py::debug_payloads_allowed`) |
| `retry_of` | UUID | ↻ Retry, and the automatic resend after consent or a credential (`chat.ts:69`) | Re-runs the stored prompt with that id. No new user message is stored. Its text and stored attachments are read back (`chat.py:527-554`). Needs `conversation_id`, else `retry_not_allowed`. Accepted only when `retry_eligibility` allows it (`_conversations_persistence.py:397-520`, enforced by `load_retry_target`): the message is a user message of this conversation, owned by this user, and its **latest** user message, not an automation run's prompt; it is still **unanswered** (every reply after it is an error reply, audit status `error` or `rbac_denied`, or a cut-off answer); its last attempt's audit status is not `rbac_denied` and its recorded `turn_error` code, if any, is retryable by `ERROR_CODE_RETRYABLE`; its attempt has **finished** (an error reply, or a later audit row of the conversation, or older than `CHAT_TURN_MAX_RUNNING_SECONDS`, 1800 s), so a prompt still running elsewhere is never run twice; and each of its stored attachments can still be read. Anything else: `retry_not_allowed`, nothing stored. A malformed id: `invalid_input` |
| `continue_of` | UUID | the **Continue** button on a cut-off answer (`chat.ts`, `useChatEngine.ts::continueTurn`), with `message: ""`, the turn's own id as `client_turn_id` and no `skill_id`, `persona_ids` or `attachment_ids` (all ignored) | Finishes a cut-off answer: the id is the answer's `message_id` / `MessageOut.id`. Needs `conversation_id`. The message must be an assistant message of this user's conversation, the conversation's **latest** message, and still `cut_off` with reason `length` (a `context_window` one is refused too); else `continue_not_allowed` (not retryable), nothing stored or called. It runs as the persona and skill that wrote the answer (read from its `group_routed` row; the persona must still be selected, else `persona_required`) in one tools-free model call whose history ends with the partial answer as the model's own turn and the user turn "Continue exactly where you stopped.". The continuation streams as `text_chunk` frames and is appended to the same stored message; the closing `response` carries the **whole** combined text (see [`response`](#response)). A failure sends an `error` frame with no `user_message_id` and changes nothing |
| `resume_of` | UUID | the **Continue** button on a failed turn that kept its tool calls (`chat.ts`, `useChatEngine.ts::resumeTurn`), with `message: ""` and the new attempt's id as `client_turn_id` | Continues the stored prompt with that id from the tool calls its failed attempt already made: the same load, claim, heartbeat and eligibility as `retry_of` (the latest user message, unanswered, not running, last attempt retryable), and also a stored set on the latest attempt's error reply (`load_resume_target`). The persona and skill of that attempt are used, `skill_id` and `persona_ids` are ignored. The stored calls are replayed to the persona's model as tool call and return messages and none is dispatched again (`Supervisor.run(resume=...)`). Needs `conversation_id`. Not together with `retry_of` (`invalid_input`). Anything else: `resume_not_allowed`, nothing stored, nothing claimed |

**Attachments.** every file is uploaded first, at attach
time, through the HTTP route: `POST /api/conversations/{id}/attachments` for
an open conversation, or `POST /api/conversations/attachments?persona_ids=…`
before the first turn (`api.uploadAttachment`). The chat frame carries only
`attachment_ids`, and the server binds those pending uploads to the user
message. The composer checks type, size and count locally first
(`packages/chat-core/src/attachmentFiles.ts::validateAttachableFiles`): at most
`ATTACHMENT_MAX_COUNT` (5) files, 10 MB per image and 25 MB per document.
When the conversation accepts sandbox files (`accepts_sandbox_files`, or on a
first turn a selected persona's `attaches_environment`), any other type up to
`sandbox_file_max_bytes` is allowed. Upload refusals become chip states:
413 "Too large", 409 "Too many files waiting to be sent" (the per-user
pending cap), 429 is retried three times then shown, and a network failure
offers Retry (`uploadFailure`). Send waits until every chip is uploaded. A
removed chip, the chips dropped on a conversation switch and the chips of a
refused send are deleted with `DELETE /api/conversations/attachments/{id}`
(best-effort; an in-flight upload is aborted). A later reference to the files is the message itself:
a retry names the message in `retry_of` and the server reads its attachments
back in upload order. Nothing is uploaded again (`load_retry_target`).

Reply files (`response.files` live, `MessageOut.files` on reload) are fetched
from `GET /api/conversations/{cid}/attachments/{id}`. Only a raster type the
server's `Content-Type` names (png, jpeg, webp, gif), served inline and at
most 5 MiB, is previewed. Web and
desktop save a blob forced to `application/octet-stream`; mobile streams the
file to its cache and opens the share sheet (`PlatformAdapter.downloadFile`).

The server checks before the turn starts, in this order. Each failure is
an `error` frame **with no `turn_id`**. Nothing is stored, no audit row or
`turn_error` trace is written, and `user_message_id` is null:

1. `retry_of` parses (`chat.py:291-297`);
2. `message` is not empty (`chat.py:300-303`);
3. `conversation_id` parses, and is present for a retry (`chat.py:307-320`);
4. on a first turn, `persona_ids` (`chat.py:332-361`);
5. `skill_id` parses (`chat.py:367-376`);
6. no inline `attachments`, then the `attachment_ids` parse and name the caller's own pending uploads for this conversation, and sandbox-only ones are allowed here (`chat.py:428-466`);
7. a candidate model can read them (`_attachment_modality_refusal`);
8. on a first turn, the selection is reachable (`chat.py:466-474`);
9. on a later turn, the conversation exists and still has a persona the user
   can reach (`chat.py:499-525`);
10. on a retry, the target may be retried and its stored attachments are
    readable by a candidate model (`chat.py:532-547`).

On a first turn, `conversation_created` goes out between steps 8 and 9.

## Server to client frames

| Frame | Pydantic model | `turn_id` | Sent | Client handler |
| --- | --- | --- | --- | --- |
| `conversation_created` | `ConversationCreatedFrame` | no | first turn, once the conversation exists | `useChatEngine.ts:645-657` |
| `routed` | none (`RoutedFrame` is typed by hand in `packages/types/index.ts:266`) | no | always, once the answering persona is known | `useChatEngine.ts:739-748` |
| `consult` | none (`ConsultFrame`, `packages/types/index.ts:249`) | no | always, per `persona_consulted` event | `useChatEngine.ts:755-769` |
| `recovery` | `RecoveryFrame` | no | always, per `llm_retrying` / `llm_fallback`; `model_name` only when the trace streams | `useChatEngine.ts:739-763` |
| `progress` | `ProgressFrame` | yes | always, whatever the Detailed view setting, on each change of step: `kind` `routing` / `thinking` / `using_tool` (with `server_name`, the server's display name, sent only after every access check allowed the call and after the repeat-call check) / `reading_results` / `consulting` (with `persona_name`) / `routing_next` (a chained turn's router is choosing the next persona). Never a tool name, argument, result or skill name; not stored. The latest one is also in `turn_state.progress` (same process from `_Turn`, another process through the bus `snapshot` op, `ask_state`) | `useChatEngine.ts` (`progress`); `Turn.progress`, cleared on text, `stream_reset`, `response`, `error`, `needs_consent`, `needs_credential` |
| `chain_step` | `ChainStepFrame` | yes (the NEW step's) | first frame of a later persona's step of a chained turn: `step` (1 = the second persona) and `user_message_id` of the prompt it still answers; the client opens a pending bubble under that `turn_id` (see §Chained turns) | `useChatEngine.ts` (`chain_step`) |
| `chain_done` | `ChainDoneFrame` | yes (that step's) | the router found no further persona needed: the step opened by `chain_step` has no answer and its pending bubble is removed; nothing is stored | `useChatEngine.ts` (`chain_done`) |
| `trace_event` | `TraceEventFrame` | no | Detailed view, or debug | `useChatEngine.ts:682-714` |
| `text_chunk` | none | yes | always | `useChatEngine.ts:821-830` |
| `stream_reset` | `StreamResetFrame` | yes | always; at most once per attempt for a regeneration, plus once at the start of each resumed or requeued attempt | `useChatEngine.ts` (`stream_reset`) |
| `tool_limit_prompt` | `ToolLimitPromptFrame` | yes | at most once per answer, whatever the Detailed view setting: the turn is paused at its soft tool-call limit (stored, no time limit) | `useChatEngine.ts` (`tool_limit_prompt`), `answerToolLimitPrompt` |
| `user_choice_prompt` | `UserChoicePromptFrame` | yes | whenever the built-in `ask_user` tool asks the employee to choose, whatever the Detailed view setting: the turn is paused (stored, expires after 24 hours) | `useChatEngine.ts` (`user_choice_prompt`), `answerUserChoice` |
| `summarised` | `SummarisedFrame` | yes | whenever an update of the conversation's rolling summary succeeds during the turn, whatever the Detailed view setting; never carries the summary text | `useChatEngine.ts` (`summarised`) |
| `tool_live` | `ToolLiveFrame` | yes | when a tool call that may show a live view starts (never for automations or Try it) | `useChatEngine.ts` (`tool_live`) |
| `environment_status` | `EnvironmentStatusFrame` | yes | while an execution-environment session start waits, whatever the Detailed view setting | `useChatEngine.ts` (`environment_status`) |
| `tool_image` | none | yes | always, before `response` | `useChatEngine.ts:832-840` |
| `response` | `ResponseFrame` | yes | the turn's last frame on success | `useChatEngine.ts:842-856` |
| `error` | `ErrorFrame` | in-turn failures only | the turn's last frame on failure | `useChatEngine.ts:857-876` |
| `needs_consent` | `NeedsConsentFrame` | yes | the turn's last frame: a pause | `useChatEngine.ts:877-885`, `971-1072` |
| `needs_credential` | `NeedsCredentialFrame` | yes | the turn's last frame: a pause | `useChatEngine.ts:886-895`, `1295-1303` |
| `title_updated` | none | no | after the first answered exchange, in the background | `useChatEngine.ts:659-677` |
| `turn_alive` | `TurnAliveFrame` | none | the process running a turn sends one on its conversation's channel with every heartbeat (30 s) | `useChatEngine.ts` (`turn_alive`) |
| `resync` | `ResyncFrame` | none | the server's bus reconnected, or a frame of the turn arrived out of sequence: frames may have been missed | `useChatEngine.ts` (`resync`) |
| `turn_state` | `TurnStateFrame` | its `turn_id` field names the running turn | in answer to `watch`, and to every watcher when the turn waits for a slot (`queued`), starts (`running`), pauses (`paused`) and ends (`idle`) | `useChatEngine.ts` (`turn_state`) |

The models are the `ChatFrame` union in `backend/api/schemas/chat.py:191-201`.
It is exported to `packages/types` through `backend/export_openapi.py:79`.

### The `turn_id` rule

`frame_turn_id` is the chat frame's valid `client_turn_id`, else the turn's
audit id (`chat.py:624`). `_turn_send` adds it to `tool_image`, `response`
and the closing frames (`chat.py:626-627`). `text_chunk` and `stream_reset`
carry it directly (`chat.py:1311-1339`).

The client drops a `text_chunk` or `stream_reset` whose `turn_id` is set and
differs from the turn in flight (`useChatEngine.ts:798`, `822`). Any of the
per-turn frames arriving when no turn is in flight is dropped too
(`useChatEngine.ts:771-772`).
So a late chunk from an earlier prompt never lands in a new bubble. `error`,
`response` and the pause frames are not checked against `turn_id`: they end
whatever turn is in flight. That is how the pre-turn errors, `session_expired`
and the router's crash frame, none of which carry a `turn_id`, still reach
the right bubble.

### `conversation_created`

`ConversationCreatedFrame`, `chat.py:488-498`.

| Field | Type | Meaning |
| --- | --- | --- |
| `conversation_id` | UUID | the new conversation |
| `personas` | `ConversationPersonaChip[]`: `id`, `name`, `icon_url` (`available` is not sent; the model defaults it to true) | the committed selection, in order |

The client takes the id as its conversation id and clears the picker. It
keeps `personas` as the open conversation's selection, because the detail
is not fetched for a conversation this session created. It then refreshes the sidebar
(`useChatEngine.ts:645-657`, `ChatScreen.tsx:126-133`).

### `routed`

`chat.py:1405-1416`. This is the `group_routed` trace payload, cut to
`_ROUTED_FRAME_KEYS` (`chat.py:1343`).

| Field | Type |
| --- | --- |
| `persona_id` | string (UUID) |
| `persona_name` | string |
| `persona_icon_url` | string or null |

`reason` and an invoked skill's `skill_id` stay on the gated `trace_event`.
The client sets `Turn.persona`, which draws the persona pill
(`personaFromRouted`, `useChatEngine.ts:107-113`).

### `consult`

`chat.py:1403-1404`. The `persona_consulted` payload, sent as is
(`PersonaConsultedPayload`, `backend/api/schemas/trace_payloads.py:96-132`).

| Field | Type |
| --- | --- |
| `target_persona_id` | string |
| `target_persona_name` | string |
| `target_skill_id` | string or null (null) |
| `status` | `started`, `success`, `rbac_denied`, `error` or `limit` |
| `tool_calls` | int |

`applyConsultEvent` (`useChatEngine.ts:70-97`) creates or updates
`Turn.consult`, which draws the handoff divider (`MessageBubble.tsx:187-193`).

### `recovery`

`RecoveryFrame`, built by `chat.py::_recovery_frame` and sent from the
turn's trace callback (`model_name`).

| Field | Type |
| --- | --- |
| `event_type` | `llm_retrying` (a retry after a temporary error, at either level) or `llm_fallback` (moved to the next backup model) |
| `wait_ms`, `attempt`, `max_attempts` | integers, on `llm_retrying` only, **always sent**: the wait before this retry, its 1-based number and the model's `max_retries`. They carry no model name, so they are safe under `locked_off`. |
| `model_name` | string, optional. On `llm_fallback` (the backup) and on `llm_retrying` (the retrying model), and only when `should_stream_trace` holds for the turn (the same gate as `trace_event`, below): on `llm_fallback` the backup's display name, from the row's `to_model_display_name` (else `to_model`); on `llm_retrying` the retrying model's `model_display_name`. Absent otherwise, so never under `locked_off` without the debug grant. |
| `turn_id` | string: the prompt's turn id, as on `trace_event`. The client drops a `recovery` frame naming a turn other than the one it would attach it to, as it does `stream_reset` and `tool_limit_prompt`. |

A retry or switch of the **background title's** model (trace actor
`title_generator`) sends **no** `recovery` frame: that model is not the
turn's, so it never reaches the recovery line or the countdown. Its rows
still stream as `trace_event` under Detailed view.

The frame carries no status code. The client also sets `Turn.retryWait` from a `llm_retrying` frame's `wait_ms` / `attempt` / `max_attempts` and shows a countdown (UX.md "Retry countdown"). The client sets `Turn.recovery`
(`retrying` / `fallback`, the later one wins) and, on `llm_fallback`,
`Turn.recoveryModel` from `model_name` (a later hop replaces it; a retry
keeps it). While the turn is pending, the bubble shows "Model busy —
retrying…" or "Switched to the backup model". After the turn ends it shows
"Model was busy — retried" or "Switched to the backup model" as a smaller
note. While the turn's details are shown (Detailed view, or the debug view
on web), a switch reads "Switched to the backup model (Mistral Large)"
(chat-core `recovery.ts::recoveryNote`, rendered by `RecoveryLine.tsx` in
chat-ui and in mobile; mobile shows the name under Detailed view).

### `tool_live`

`{type: "tool_live", turn_id, call_id, tool, server_id, server_kind, max_fps, kinds, handle}`, sent by `backend/environments/live_view.py::announce` through the turn's sender (over the bus to the owner's channel only) when a service tool or an environment's declared tool that streams starts its call. It carries ids and the access handle only, never frame data.
- `server_kind` is `service` or `environment`; `kinds` is a subset of `frame`, `text`; `max_fps` is the most frames per second the call may send.
- `handle` opens the view: `POST /api/live-view/stream` with `{handle}` in the body (never the URL) streams `multipart/x-mixed-replace` until the call ends (404 once it has; 429 `stream_viewers_full`). It expires a little after the call's timeout. See ARCHITECTURE.md "The live view relay".
- Live only: not stored, not replayed on a resync. The call's last frame is kept as an attachment of the answer.
- The client (`packages/chat-core/src/toolLive.ts`, `useChatEngine.ts`) keeps `Turn.liveViews` (`{callId, tool, serverId, serverKind, maxFps, kinds, handle}`, one per call, keyed by `call_id`). An entry goes when the call's `service_call` / `environment_live_view` trace row arrives (it carries the `call_id`), when the view's own stream ends (`ToolLiveView` reports it, `endLiveView` in the engine), when a `progress` frame of kind `reading_results` arrives (always sent, whatever the Detailed view setting; a tool returned, and tools run one at a time, so none is running). The last two mark the entry `ending` instead of removing it, so the view can finish (announce its final line, close a stream the server has not closed within 2 s) and then report its own end, which removes it, and when the turn ends (`response` or `error`). A frame naming another turn is ignored. A page reload or a resync restores no entry, so no live view is shown for a call in progress at that moment.
- `packages/chat-ui/src/components/ToolLiveView.tsx` opens the stream (`api.openLiveView(handle, signal)`, one `POST` with the handle in the body), reads the multipart body with `LivePartReader` (`liveViewParts.ts`: parts by their `Content-Length`; a non-JPEG frame, an unknown type or an oversize part ends the view), shows NOTHING until the first part, keeps only the newest picture's object URL (revoking the one before), and aborts the request when the entry goes, the component unmounts, the call ends, or a part is malformed or the read fails (the connection and the user's relay slot are released at once). The open goes through `openLiveViewRetrying` (`liveViewOpen.ts`): the announcement reaches the browser before the runner has registered the stream, so a 404 is retried about once a second for at most 30 s in the chat (Try it passes 120 s) and never past the handle's expiry, or until the caller aborts; a 410 (`stream_ended`: the call is over) stops it at once; a 429 twice, backed off; any other status stops. A view that never opens shows nothing and no error. The status line is shown at once, but the polite live region announces at most about one line a second, and the final line is announced when the stream ends (the entry is dropped about 1.5 s later so it is heard).

### `environment_status`

`{type: "environment_status", turn_id, environment_id, environment, state, message?}`, sent by `backend/environments/dispatch.py` through the turn's sender while a sandbox start waits. The starting call sends it, and so does a racing call waiting on that start.
- `environment` is the environment's display name.
- `state` is `starting`, then `ready` or `failed`.
- A `failed` frame's `message` is **employee copy**, never the model's tool-error sentence (which can name runner settings, Docker versions or CVE ids). For a ceiling it is "The «name» environment is busy right now: too many sandboxes are running. Try again in a few minutes."; otherwise it is "The «name» environment couldn't start. If this keeps happening, contact your administrator.". The model still gets its own detailed sentence as the tool error.
- Every start that sent `starting` ends with `ready` or `failed`. One guard around the whole start in `dispatch.py::_ensure_session` sends `ready` on any successful return and `failed` on any exception, so no exit is missed. The exception is a cancelled turn, which sends nothing; the client clears the line when the turn ends.
- A reused session sends nothing.

The client (`packages/chat-core/src/environmentStatus.ts::applyEnvironmentStatus`) keeps `Turn.environmentStarts` (`{key, environment, state: starting | failed, message?}`, where `key` is the frame's `environment_id`, one entry per environment, keyed by `environment_id` (display names are not unique), in arrival order). `ready` removes the entry, `failed` keeps it with the message, and `response` / `error` clear it. A frame naming another turn is dropped, as for `stream_reset` and `tool_limit_prompt`. The state is live only (never stored), so a reload shows nothing.

### `trace_event`

`TraceEventFrame`, `chat.py:1443-1455`.

| Field | Type |
| --- | --- |
| `event_type` | string (`TraceEventType`, `backend/db/constants.py:167-217`) |
| `sequence` | int |
| `actor` | string (`supervisor`, `subagent`, `chat`, `title_generator`, …) |
| `payload` | object |
| `turn_id` | string. The prompt's turn id, as on the other per-turn frames: the client's `client_turn_id` echoed, else the audit id. |
| `ts` | ISO-8601 datetime, optional. The event's own instant: one `datetime.now(UTC)` taken in `_write_trace` and given both to the stream callback and to the insert, so it equals the stored row's `timestamp` exactly (and a reloaded conversation's `TraceEventOut.ts`). Absent from an older server and on the Studio Assistant socket. The two LLM debug payload rows (`llm_request_payload`, `llm_response_payload`) are stream-only, so their `ts` matches no stored row. |

`turn_id` matters for a row written after the turn ended: the first turn's
title (`llm_step_models`, purpose `title_generation`) is generated
in the background and can arrive while the employee's next turn runs. The
client routes a `trace_event` to the turn with that id; with no `turn_id`, or
one no turn on the client has, it falls back to the current turn, else the
last one (`useChatEngine.ts`, the `trace_event` branch).

**When sent.** Every trace event written during the turn is sent if
`should_stream_trace` holds (`chat.py:683`). That is true when:

- the stream is on: `locked_on`, or `default_on`/`default_off` with the
  frame's `detailed_view` true; **or**
- debug is open for the turn (the grant and `debug: true`). Debug sends the
  full trace stream even with Detailed view off, and even under `locked_off`.

`routed`, `consult` and `recovery` are the only trace-derived frames sent
otherwise (`chat.py:1373-1455`).

The client appends every `trace_event` to `Turn.traceEvents` of its own turn
(`turn_id`, above; `useChatEngine.ts:696-737`). `TracePanel` draws them only while Detailed
view is on (`MessageBubble.tsx:367-369`). It hides `identity_proxied`,
`response_synthesized`, `turn_error` and the two debug payloads
(`TracePanel.tsx:27-35`) and collapses when the turn ends. The debug
payloads render separately (see [Debug payloads](#12-debug-payloads)).

The events a chat turn can write:

| `event_type` | Written by | Payload (main keys) | Also sent as |
| --- | --- | --- | --- |
| `policy_blocked` | `supervisor.py:371`, `groups/base.py:2415` | `reason` | |
| `clarification_requested` | `supervisor.py:429` | `question` | |
| `output_validation_retry` | `llm.py:558` | `agent_purpose`, `attempt`, `rejected`, `feedback` | |
| `rbac_check` | `supervisor.py:464` (the persona), `groups/base.py:3042`, `3325` (each call) | `persona_name` and `granted`; on the skill path `skill_name` and `granted` (`groups/base.py:3045`) | |
| `rbac_denied` | `supervisor.py:449`, `groups/base.py` | `persona_name`, `reason`, … (never a skill name on a denial) | |
| `group_routed` | `supervisor.py:486` | `persona_id`, `persona_name`, `persona_icon_url`, `reason` (`single_persona`, `routed`, `skill_invoked`, `chained`), `skill_id` when invoked | `routed` |
| `tool_selected` | `groups/base.py:3316` | `persona_name`, `mcp_server`, `mcp_tool` | |
| `skill_selected` | `groups/base.py:3033` | `skill_name` | |
| `identity_proxied` | `groups/base.py:3941` | `integration`, `auth_type`, `per_user_identity` | |
| `tool_called` | `groups/base.py:4050` | `tool`, `arguments`, `mcp_server_id`, `mcp_server`, `mutating`, `ask_skipped` | Shown in Detailed view as "Called: tool · key=value … · write · no card (…)" (chat-core `describeToolCalled`): the `arguments` the payload holds, as `key=value` pairs (a value over 60 characters and a line over 120 are cut with `…`, keys left out are counted "N more arguments not shown"; a value whose key looks like a secret draws as `••••`, at any depth), `· write` when `mutating`, `· no card (your grant \| tool setting \| workspace)` from `ask_skipped`. A row with arguments has a disclosure (web button with `aria-expanded`, mobile tap on the row) that opens them as pretty JSON (capped at 20,000 characters). A `tool_confirm` row draws its (redacted) `arguments` the same way. Copy event copies the payload as recorded. |
| `tool_result` | `groups/base.py:2698` | `result` (the FULL result), `model_cut` when the result sent to the model was cut (`{call, sent_chars, full_chars}` — sizes only, never text) | |
| `tool_call_deduplicated` | `groups/base.py:2819` | `persona_name`, `mcp_server`, `mcp_tool`, `repeat`, `mutating`, `action` (`replayed`, `refused`, `ended_loop`) | |
| `undeclared_tool_denied` | `groups/base.py:3122`, `3177` | | |
| `error` | `groups/base.py:3807`, `3919`, `4126` | `error`, `tool` | |
| `persona_consulted` | `groups/base.py:3538`–`3851` | as `consult`, plus `model_cut` on the final row of a consult whose answer was cut for the consulting model (same shape) | `consult` |
| `tool_limit_paused` | `groups/base.py::_enforce_tool_budget`: once per answer, when the loop paused at its soft tool-call limit | `calls_made`, `soft_limit`, `hard_limit` (null when there is none), `outcome` (`continue`, `stop`; `timeout` only on rows) | written by the attempt that resumes the paused turn, after the `turn_paused` row |
| `user_choice` | `supervisor.py`: a question the `ask_user` tool put to the employee and how it ended | `question`, `options` (`[{label, description}]`), `multiple`, `allow_other`, `outcome` (`answered`, `skipped`, `expired`), `answer` (the labels chosen), `other_text_chars` (the length of what the employee typed under Other — the text itself is never in a trace row or an audit step; decision 2026-10-29), `call_id` | written once per question (a requeued attempt finds the row and skips it) by the attempt that resumes the paused turn, after its `turn_resumed` row (the pausing attempt wrote `tool_called` and a `turn_paused` row with `reason` `user_choice`). Shown in Detailed view as "Asked you: … — you chose …; typed their own answer (N chars)" (chat-core `describeUserChoice`) |
| `step_limit_reached` | `supervisor.py` (the run stopped at its hard tool-call limit — never written for an answer with no hard limit; not after a stop at the soft-limit pause) | `completed_calls`, `cap` — the effective hard limit (the lowest across the conversation's selected personas) | |
| `llm_retrying` | `llm.py` (loop level) and `retry_transport.py` `before_sleep` (transport level), one row per retry at either level | `model_name`, `model_display_name`, `status_code`, `error_kind` (an in-stream provider error's kind — `overloaded`, `rate_limited`, … — else null; Detailed view's line shows it in place of the code), `attempt`, `max_attempts`, `wait_ms`, `wait_source` (`retry_after` \| `exponential_jitter` \| `fixed` \| `rate_limit_reset`), `rate_limit` (`{retry_after, remaining, reset, reset_at}`, `reset_at` mapping each parsed reset header to ISO UTC, omitted when empty), `retry_after_ms` (alias of `wait_ms`, kept for one release) | `recovery` |
| `llm_fallback` | `llm.py::_walk_backups` (one per hop) | `from_model`, `from_model_display_name`, `to_model` (the provider's model identifier), `to_model_display_name`, `to_backup_position`, `status_code`, `error_kind`, `reason` (`retry_exhausted`, `model_error`, or `retry_after_exceeds_cap` with `requested_wait_ms` and, `wait_source`: `retry_after` \| `rate_limit_reset`), `via_chain` | `recovery` (with `model_name` when the trace streams) |
| `llm_refused` | `llm.py::_walk_backups`, once when a walk ends on a permanent provider refusal | `model`, `model_display_name`, `status_code`, `provider_code` (the provider's own code: Gemini `status`, OpenAI-compatible `code`/`type`, Anthropic `error.type`), `category` (`billing` \| `auth` \| `forbidden` \| `not_found` \| `too_long` \| `rejected`), `message` (the provider's text, truncated, links replaced with `[link]`) | none (Detailed view / debug only) |
| `llm_fallback_skipped` | `llm.py` | `model`, `model_display_name` and `backup_position`, `reason`, `via_chain`. An unusable entry AHEAD of the list's first usable model is traced too, before the first call, with `backup_position: 0` | |
| `answer_continued` | the Continue turn (`_process_continue`) | `message_id` | first row of a Continue turn's own audit id; marks it as a Continue so `retry_eligibility` leaves it out of the prompt's attempts |
| `turn_resumed` | the resumed turn (`Supervisor._run_turn`) | `calls` (how many stored calls were replayed), `persona_id` | first row of a `resume_of` turn's own audit id. Unlike `answer_continued` the audit row IS an attempt of the prompt: its failure or its success decides `retry_eligibility` like any other |
| `answer_cut_off` | `llm.py::_note_final_answer`, also written by the Continue turn | `model`, `model_display_name`, `output_tokens`, `purpose` (`tool_loop`, `synthesise` or `admin_assistant`), `reason` (`length` or `context_window`) | written once for a final answer that ended on the model's output limit after some text; shown with the other trace rows under Detailed view |
| `llm_stream_regenerated` | `llm.py:1655` | `reason`, `model`, `from_model`, `to_model`, `from_model_display_name` and `to_model_display_name`, `status_code`, `error_kind`, `error` | (the awaited `stream_reset` comes first) |
| `llm_step_models` | `llm.py:1203`: once per agent step and purpose, when the step ends — the routing call, the guard, the persona's run (its tool loop, a tools-free answer and a regeneration together), a consult's nested run, a step-limit summary, the title (sequence `TITLE_TRACE_SEQUENCE`, after the turn) | `purpose` (`MODEL_STEP_PURPOSES`: `route`, `policy_guard`, `tool_loop`, `consult`, `synthesise`, `title_generation`, …), `models` (every model the step called, in order: `display_name`, `identifier`, `provider`, `role` `primary`/`backup`, `backup_position` and `via_chain` on a backup, `calls`, `retries`, `failed`, and `failure_kind: "output_limit"` on a model that ran out of output room), `usage` (per model, aligned with `models`: `input_tokens`, `output_tokens`, `requests`) — **in the frame only on a DEBUG turn**; always in the stored row; never in a reloaded conversation | |
| `response_synthesized` | `supervisor.py:584` | `response_length`, `source` | |
| `turn_error` | `chat.py:648` | `code`, `skill_id` when invoked | |
| `llm_request_payload` | `backend/agents/debug_payload.py`, emitted by `TrackedModel`: **debug only, never stored** | One per model request (see below): `agent_purpose`, `actor`, `model_name`, `model_display_name`, `provider`, `role`, `backup_position`, `call_index`, `final_answer`, `system_prompt`, `system_prompt_missing`, `tools`, `output_tools`, `history`, `message`, `after_message`, `sizes` | |
| `llm_response_payload` | `llm.py:852`, `921`, `1070`, `1142`: **debug only, never stored** | `agent_purpose`, `model_name`, `actor`, `response`, `usage`, `messages` | |

`autonomy_denied` applies only under an automation's ceiling, `direct_answer`
has no writer, and `admin_confirm` and `skill_unavailable`
belong to the Studio Assistant and to automations. A chat turn writes none of
them.

### `text_chunk`

`chat.py:1311-1322`.

| Field | Type |
| --- | --- |
| `turn_id` | string |
| `content` | string: a delta of the answer |
| `offset` | integer: where `content` starts in the text streamed since the turn began or its last `stream_reset` (never reset by a tool round) |

The server merges the chunks of one turn into fewer frames (the bus flushes
every 50 ms or at 4 KB, always before another frame of the turn; chunks merge
only when one continues the other, and the merged frame keeps the first
`offset`). The client appends a chunk only when its `offset` equals the text it
already has (`Turn.streamedChars`, zeroed by `stream_reset`). A client that
joined the turn midway - a reload, a second device, a tab on another backend -
takes the text so far from the `turn_state` frame's `text` (its
position is simply its length) and streams on from there
(`packages/chat-core/src/streamedText.ts`): a chunk that starts past the text it
has is held (`Turn.heldChunks`) until the snapshot catches up; a chunk the
snapshot already covers is dropped; a merged chunk that straddles the end
contributes only its tail; a snapshot behind the text on screen is ignored, so a
later empty `turn_state` never shortens it; `stream_reset` clears the text and the
held chunks. Chunks and a `turn_state` that arrive before the conversation read
lands are kept and applied by the hydration. A frame with no `offset` (an older
server) is appended as before.

The persona's answer, as it is written. Text from a tool round is held back
until it passes `STREAM_TEXT_HOLDBACK_CHARS` (120, `backend/constants.py:385`).
A shorter preamble before a tool call never streams. A longer one streams,
and `response` later replaces it (`llm.py::FinalTextStreamer`). A consulted
persona's text never streams. A step-limit summary streams too
(`synthesise_tool_calls` → `run_agent_streaming_fallback`,
`supervisor.py:559`, `852`). A model that cannot stream sends the whole
answer as one chunk after the run (`supervisor.py:575-579`). The client
appends each chunk to `Turn.responseText`. The "… is working…" placeholder
disappears with the first chunk (`MessageBubble.tsx:211-215`).

### `stream_reset`

`StreamResetFrame` (`chat.py:1325-1339`). The awaited
`_stream_reset_cb` sends it from `llm.py::regenerate_final_answer`, before
the regenerated answer's first chunk.

| Field | Type |
| --- | --- |
| `turn_id` | string |
| `reason` | `connection_dropped` (the connection to the model broke) or `model_error` (the provider reported an error) (`llm.py::_stream_reset_reason`; only a real connection failure is `connection_dropped`); or `resumed` (below) |
| `model` | `backup` (the persona's or skill's backup model reads the input) or `same` |

It is sent when the final answer fails after a chunk reached the client and
the failure is the model's (`llm.py::stream_failure_regenerable`). A
content-filter stop is not regenerated. A regeneration sends it at most once
per attempt, whatever the Detailed view setting.

**`resumed`.** Every claimed attempt that carries an earlier
attempt's frame id (`paused_turn_id`) keeps the turn's `turn_id` but starts its
text over at offset 0: a paused turn answered, a turn handed back to the queue or
requeued when its runner stopped or died (with or without a checkpoint - a
tool-less answer cut off mid-stream included), and a Continue of a cut-off answer
 requeued the same way. `chat.py` therefore publishes `stream_reset`
`{reason: "resumed", model: "same"}` when such an attempt starts, before its first
chunk (`_process_turn` and `_process_continue`); a first attempt sends none. The client empties the text, the held chunks and
`Turn.streamedChars`, and shows **no** regeneration note. For a Continue it goes back to
the continued answer's base text (`Turn.continuing.base`) instead of empty. An
installed mobile build older than this change does not know `resumed` and shows
its regeneration note on a resume. Without it a client
that followed the earlier attempt would keep its text and splice the new one
on (a follower) or freeze on it (the client that sent the prompt).

The client empties `Turn.responseText` and sets `regenerating` and
`regenerationReason`. It moves a consult divider's split point back to 0
(`useChatEngine.ts:797-819`). `regenerationNote` (`packages/chat-core/src/regeneration.ts`)
then shows one of these:

- "↻ Connection dropped — regenerating the answer (backup model)…", or
  "(same model)";
- "↻ The model failed mid-answer — regenerating…".

Once text streams again, and after the answer, it shows "Regenerated after
a dropped connection" or "Regenerated after a model error".

### `tool_limit_prompt`

`ToolLimitPromptFrame` (a PAUSE). Sent by
`chat.py::_process_turn` when the turn pauses at the answer's soft tool-call
limit (the lowest "Ask to continue after" across the conversation's selected
personas — ARCHITECTURE.md §Tool-call limits and the soft-limit pause): the
`ask_to_continue` callback raises `TurnPausedError`, the turn stores its state
and **ends its task**, and this frame carries the stored question. At most once
per answer, a consult included; never for an automation. The question has **no
time limit** and is stored with the turn, so it is sent again on `watch` after a
reload, from another device, or after a server restart.

| Field | Type |
| --- | --- |
| `request_id` | string — the paused attempt's claim token (hex); the reply names it, so it is matched with no turn in memory |
| `turn_id` | string |
| `calls_made` | int: tool calls the answer has made so far |
| `soft_limit` | int |
| `hard_limit` | int \| null: the effective hard limit Continue runs on to; `null` when the answer has no hard limit (every selected persona has it off) — Continue then runs on with no limit |

(`timeout_seconds` no longer exists.) **The reply** is a client → server
frame, `tool_limit_reply` (`ToolLimitReply`; in `ws_router.REPLY_FRAME_TYPES`,
taken by the endpoint's `reply_hook`, never a turn):

| Field | Type |
| --- | --- |
| `type` | `"tool_limit_reply"` |
| `request_id` | the prompt's |
| `turn_id` | the prompt's |
| `conversation_id` | optional: the conversation, so a late answer is told where it now is (`turn_state`) |
| `continue` | bool: `true` Continue, `false` Stop here |

The reply is scoped to the caller's own paused turns (another user's `request_id`
matches nothing) and **the first one wins**: it atomically takes the turn
(`paused → queued`) and starts it as a new attempt, which goes through the
runner's queue (`turn_state` `queued` → `running`, same `turn_id`). `true`: the
call is planned again and runs, and the loop goes on to the hard limit (or with
no limit when `hard_limit` is null) without asking again. `false`: the tool
calls stop and the answer is written from what was gathered (a normal
`text_chunk` … `response` ending). A late or unknown reply is dropped and, with
`conversation_id`, answered with the conversation's current state. The stored
`tool_limit_paused` row (written by the resumed attempt) records the outcome.

The client sets `Turn.toolLimitPrompt` and `Turn.pausedFor = "tool_limit"` (when
the frame's `turn_id` is the turn in flight, or from `active_turn.question` on a
reload) and the bubble shows "The assistant has made N tool calls for this
answer. Continue?" with **Continue** / **Stop here** (`ToolLimitPrompt.tsx`;
mobile's own). `answerToolLimitPrompt(turnId, continue)` sends the reply and
clears it; it is also cleared when the turn goes on (`turn_state` `running`), by
`response` or `error`, never by a clock.

### `user_choice_prompt`

`UserChoicePromptFrame` (decisions 2026-10-29). Sent by
`chat.py::_process_turn` when the built-in `ask_user` tool asks the employee to
choose: the handler (`backend/builtin_tools/ask_user.py`) validates the question
and raises `TurnPausedError("user_choice")`, the engine adds the model's own call,
and the turn stores its checkpoint, marks the prompt `paused` with `wait_reason`
`user_choice` and **ends its task** — the same paused turn the soft-limit
question uses. This frame carries the stored question; it is sent again on
`watch` (and read from `active_turn.choice`) after a reload, from another device
or a restart. The question **expires 24 hours** after the turn paused: the turn
then resumes as if Skip was pressed. A paused turn holds no slot and counts
against nobody's running-turns limit.

| Field | Type |
| --- | --- |
| `request_id` | string — the paused attempt's claim token (hex); the reply names it |
| `turn_id` | string |
| `question` | string, at most 300 characters. **Plain text written by the model** |
| `options` | `{label, description \| null}[]`, 2–6, label at most 80, description at most 200. **Plain text written by the model** |
| `multiple` | bool: checkboxes instead of radios |
| `allow_other` | bool (default true): an "Other" row with a text field |

Everything the model wrote is rendered as text — never markup or a link — and the
card says the question and options are the assistant's. A call outside the limits
is refused back to the model with a sentence (a tool error it can retry), and the
tool is refused with a sentence in an automation or other unattended run and in a
consulted persona's nested run (only the answering persona asks).

**The reply** is a client → server frame, `user_choice_reply` (`UserChoiceReply`;
in `ws_router.REPLY_FRAME_TYPES`, taken by the endpoint's `reply_hook`):

| Field | Type |
| --- | --- |
| `type` | `"user_choice_reply"` |
| `request_id` | the prompt's |
| `turn_id` | the prompt's |
| `conversation_id` | optional: so a late or refused reply is told where the conversation is (`turn_state`) |
| `answer` | string[]: the option labels chosen (each must be one offered, none twice) |
| `other_text` | string \| null: what was typed under Other (only when `allow_other`; at most 1000 characters) |
| `declined` | bool: Skip |

It is validated **server-side** against the stored question: a single-choice
question takes exactly one selection in all (a label or the Other text), a
multiple one at least one. Only the conversation's owner can answer (another
user's `request_id` matches nothing) and **the first answer wins**: it atomically
takes the turn (`paused → queued`) with the answer stored in the encrypted
checkpoint, and the turn resumes as a new attempt — the SAME run: its earlier
calls are replayed, the `ask_user` call is completed with the answer as its
result (`{answer: [labels], other_text?}`, or `{declined: true}`), nothing is
dispatched again. An invalid, late, already-answered or foreign reply is dropped
and answered with the current `turn_state`. A reply that arrives after the 24
hours resumes the turn as expired.

The client sets `Turn.userChoicePrompt` and `Turn.pausedFor = "user_choice"` (when
the frame's `turn_id` is the turn in flight, or from `active_turn.choice` on a
reload). `answerUserChoice(turnId, {answer, otherText, declined})` sends the reply,
clears the card and appends the collapsed one to `Turn.userChoices`.

### `summarised`

Sent by `chat.py` when the turn's rolling summary was updated (ARCHITECTURE §Rolling conversation summary). It is live only, but the
conversation remembers the line: on reload `MessageOut.summary_note` marks the
prompt it belongs to.

| Field | Meaning |
| --- | --- |
| `turn_id` | the prompt's turn id; when the client has no turn with that id it marks the turn in flight (else the last one) |
| `first` | true on the conversation's first summary: the client draws the thread line under this turn's prompt (`Turn.summaryNote`) |

Every frame moves the engine's `summaryVersion`, so an open "Show summary" reads
the text again (`GET /api/conversations/{id}/summary`). The text is never in a
frame.

### `tool_image`

`chat.py:1034-1051`.

| Field | Type |
| --- | --- |
| `turn_id` | string |
| `data` | base64 |
| `media_type` | an allowed image type (`ALLOWED_IMAGE_MEDIA_TYPES`) |

One frame per image in the last successful tool call's result, up to
`MAX_IMAGES_PER_MESSAGE` (5) and at most `MAX_IMAGE_BYTES` (10 MB) each.
They are sent after any closing frame and before `response`. The client
appends each to `Turn.toolImages` (`MessageBubble.tsx:371-389`). The same
images are stored with the answer, so a reload shows them.

### `response`

`ResponseFrame`, `chat.py:1052-1059`.

| Field | Type |
| --- | --- |
| `turn_id` | string |
| `content` | string: the whole answer, the clarifying question, or the chat policy's refusal |
| `clarification` | bool: the answer is a clarifying question |
| `files` | `ReplyFile[]` (`{id, filename, media_type, byte_size}`): files a sandbox delivered from `/work/out` with this answer, downloaded through `GET /api/conversations/{cid}/attachments/{id}`. The built-in `download_file` tool delivers through the same field: no separate frame exists for it, its file is just one more entry here (and on reload in `MessageOut.files`) |
| `skills_changed` | bool (default false): the turn's built-in skill tools (`create_my_skill` / `update_my_skill` / `delete_my_skill`) changed the caller's personal skills. The client refetches its skills and personas without a reload (`useChatEngine`'s `onSkillsChanged`); no chip, no other effect |
| `suggested_prompt` | string or null: the next message the turn suggested the employee may send (built-in `suggest_next_prompt`, the last call wins), already one trimmed line of at most 200 characters. Null almost always. The same text is stored encrypted with the answer (`messages.suggested_prompt`) and returned on reload by `MessageOut.suggested_prompt`. Only `response` carries it: a failed turn stores no answer, so `error` and the pause frames never do |
| `save_as_suggestion` | `{kind, request}` or null: the chip the turn offered (built-in `suggest_save_as`, the last call wins), `request` one trimmed line of at most 300 characters. Null almost always, and on every non-`response` frame. Stored encrypted with the answer (`messages.save_as_suggestion`) |
| `user_choices` | `UserChoiceOut[]`: the questions the turn's `ask_user` calls put to the employee, oldest first, with how each ended; stored with the answer (`messages.user_choices`, encrypted) and returned on reload by `MessageOut.user_choices`. Empty almost always. They replace the cards the client built from its own answers while the turn ran |
| `cut_off` | bool (default false): the answer ended on the model's output limit after some text (`finish_reason: length`) and is stored and shown as the partial text. The bubble adds "This answer was cut off — the model reached its length limit." with **Continue** and ↻ Retry (latest turn only). A Continue's `response` carries the new state: false once the continuation ended normally, true when cut off again |
| `cut_off_reason` | `length`, `context_window`, `stopped` or null (`stopped`: the user pressed Stop while the answer was being written, the partial text is the answer, the bubble says "You stopped this answer" with Continue and Retry). Null when `cut_off` is false. `length`: the model's output limit, Continue is offered. `context_window`: the provider stopped it because the conversation filled the model's context (Anthropic/Bedrock `model_context_window_exceeded`); the bubble says "This answer was cut off — the conversation is too long for the model to finish it. …" with ↻ Retry only, and `continue_of` on it is refused. Becomes `Turn.cutOffReason` |
| `workspace_daemons_restarted` | bool (default false): set only on the frame of a stopped answer (`cut_off_reason: "stopped"`) whose Stop reached a call in a workspace sandbox with background processes, which the runner restarted. Becomes `Turn.workspaceDaemonsRestarted`, which draws the quiet line "Workspace background processes were restarted."; on a reload it comes from `MessageRetryOut.workspace_daemons_restarted` of the latest prompt (the latest attempt's `turn_stopped` trace row). |
| `tool_results_compacted` | bool (default false): the answer's tool loop replaced older tool results with stubs. Stored on the answer (`messages.tool_results_compacted`) and returned on reload by `MessageOut.tool_results_compacted`; becomes `Turn.toolResultsCompacted`, which draws the quiet note "Some earlier tool results were compacted to make room." Sent on a normal and a stopped `response`; a Continue's frame omits it and the client keeps the answer's |
| `message_id` | UUID or null: the stored assistant message: what a Continue names in `continue_of`. Becomes `Turn.messageId`. On a Continue's `response` it is the same id |
| `user_message_id` | UUID or null: the stored prompt, so a cut-off answer can be retried with the same `retry_of` an `error` frame supports. Null on a Continue's frame |
| `wrote_tools` | string[] (default empty): the explicitly mutating tools the turn dispatched, as on `error`; ↻ Retry of a cut-off answer asks first when it is not empty. Empty on a Continue's frame |

The client replaces `responseText` with `content`, sets `status: "done"`
and `isClarification`, and refreshes the sidebar (`useChatEngine.ts:842-856`).
A clarifying question gets a "?" mark (`MessageBubble.tsx:399-429`).

**A cut-off answer and Continue.** With `cut_off: true` the turn
stays `done` with its text and `Turn.cutOff`; `Turn.retryable` /
`wroteTools` / `userMessageId` come from the same frame, so ↻ Retry (the
#retry rules: it re-runs the prompt, the partial staying above as the record)
is offered on it (`retry.ts::canOfferRetry`). **Continue**
(`useChatEngine.ts::continueTurn`, offered when `retry.ts::canContinue`) does
not add a turn: the **same** turn goes back to `pending` with
`Turn.continuing = {base}` (the text it continues from), sends the
[`continue_of`](#client-to-server-the-chat-frame) frame with the turn's own id
as `client_turn_id`, and `text_chunk` frames append to `responseText` as for
any answer. A `stream_reset` falls back to `base`, not to an empty bubble
(the regenerated continuation starts again from the same prefix). The closing
`response` replaces the text with the whole combined answer and sets or
clears `cutOff` from its `cut_off`. An `error` frame during a Continue sets
`Turn.continueError` and leaves the bubble as it was (status `done`, the
text, the note, Continue and Retry), not an error bubble. A dropped socket
needs no special case: the reconnect re-reads the conversation, which shows
whatever the server stored.

### `error`

`ErrorFrame`, built by `_error_frame` (`chat.py:1074-1097`).

| Field | Type | Meaning |
| --- | --- | --- |
| `code` | string | below |
| `detail` | string | the text shown on the error line |
| `retryable` | bool | from `ERROR_CODE_RETRYABLE` (`backend/constants.py:633-669`), except that a failure after the answer was stored is never retryable (`chat.py:661`) |
| `wrote_tools` | string[] | the explicitly mutating tools the turn dispatched before it failed (those of the attempts a Continue resumes included), each once, as `"<tool> (<server display name>)"` (`groups/base.py::TurnWrites`). Empty before the prompt was stored |
| `skills_changed` | bool (default false) | as on `response`: a turn can write a skill and then fail; the client refetches its skills and personas |
| `workspace_daemons_restarted` | bool, sent only when true (absent otherwise: every other error frame is unchanged) | true only with `code: "stopped"`: the Stop reached a call in a workspace sandbox with background processes and the runner restarted them. Becomes `Turn.workspaceDaemonsRestarted` (the quiet line "Workspace background processes were restarted."); same field as on `response` |
| `user_message_id` | UUID or null | the stored prompt. Null for a failure before it was stored |
| `can_continue` | bool (sent only when true) | the turn made at least one tool call before it failed with a retryable code and the server stored them encrypted on the error reply (`messages.resume_state`). The bubble then shows **Continue** (`resume_of` = `user_message_id`) before ↻ Retry. Absent (false) when it made no call, failed with a code no second try fixes, the set was too large to keep (`RESUME_STATE_MAX_CHARS`), or storing it failed |
| `turn_id` | string | in-turn failures only (sent through `_turn_send`) |
| `conversation_id` | UUID (absent on a turn's own failure) | set on the `stopped` error the server stores for a turn that is queued, paused or dead (`chat_pauses.py::_store_stopped_turn`), which a client may have asked for in a conversation it is not showing (the Dashboard's Stop). **A client drops an `error` or `response` frame whose `conversation_id` differs from the conversation it shows**; without this a Stop of another conversation ended the open one's running turn |

The client sets `status: "error"`, `errorDetail`, `retryable` (strictly
`=== true`), `wroteTools` and `userMessageId` (`useChatEngine.ts:857-876`).
The bubble shows `detail` in the error colour. ↻ Retry shows on the latest
turn when `retryable` and `userMessageId` are set (`retry.ts::canOfferRetry`,
`ChatScreen.tsx:1040-1047`). With `can_continue` it also sets `canResume`, and
**Continue** shows before it (`retry.ts::canResumeTurn`).

**Pre-turn codes**: no `turn_id`, `user_message_id` null, nothing stored.

| Code | Sent when | `retryable` |
| --- | --- | --- |
| `session_expired` | the per-turn re-auth failed. The socket closes with 4001 (`chat.py:229-237`) | false |
| `empty_message` | empty `message` with no `retry_of` (`chat.py:301-303`). This currently includes an attachments-only send, a known bug | false |
| `invalid_input` | malformed `retry_of`, `conversation_id`, `persona_ids` or `skill_id`, more than 20 personas, or a selected persona not available (`chat.py:296`, `313-316`, `338-341`, `353-360`, `372-375`, `469-472`) | false |
| `retry_not_allowed` | `retry_of` without `conversation_id`, or a target that may not be retried (`chat.py:318-320`, `536-541`, `RETRY_NOT_ALLOWED_DETAIL`) | false |
| `resume_not_allowed` | `resume_of` without `conversation_id`, or a prompt that may not be continued: not the latest user message, already answered, possibly still running, its latest attempt kept no tool calls (or failed with a code no retry fixes), its stored set unreadable, or one of its files can no longer be read (`chat.py::_retry_refusal_frame`, `RESUME_NOT_ALLOWED_DETAIL`). Nothing is stored or claimed | false |
| `continue_not_allowed` | `continue_of` without `conversation_id`, or a message that is not an assistant message of this user's conversation, not its latest message, or no longer cut off (`chat.py::_process_continue`, `CONTINUE_NOT_ALLOWED_DETAIL`) | false |
| `persona_required` | first frame with no persona, or a conversation with no reachable persona. The text depends on the case: never selected, dropped out, or an automation's monitoring conversation (`chat.py:343-347`, `513-524`) | false |
| `invalid_attachment` | an attachment did not decode or failed validation (`chat.py:407-425`) | false |
| `model_no_image_support`, `model_no_document_support` | no candidate model reads the attachment's kind (`chat.py:435-444`, `542-547`) | false |
| `not_found` | `conversation_id` is not one of the user's (`chat.py:500-506`) | false |
| `turn_in_progress` | a chat frame for a conversation whose turn is still queued or running: one turn at a time per conversation. Nothing stored | false |
| `server_restarting` | a chat frame while the process drains for shutdown. Nothing stored | false |
| `internal_error` | the bare router frame after a turn task crashed (`ws_router.py:347-361`). No retry fields at all. Unlike the rest of this table it can follow a stored prompt (see [One turn at a time](#one-turn-at-a-time)) | (absent: read as false) |

**In-turn codes**: these carry `turn_id`, `user_message_id` and
`wrote_tools`. Each writes a `turn_error` trace row
`{code, skill_id?}` (`chat.py:643-663`), stores the `detail` as the turn's
assistant reply, and writes the audit row (`chat.py:974-1023`), all before
the frame is sent (`chat.py:1025-1027`).

| Code | Sent when (`chat.py`) | `retryable` |
| --- | --- | --- |
| `profile_denied` | the user's security profile refused a tool (761-768) | false |
| `rbac_denied` | access lost mid-turn, or the routed persona dropped out (770-776) | false |
| `undeclared_tool` | a skill no longer declares the tool (778-796) | false |
| `persona_required` | backstop: the selection dropped out between the check and routing (798-807) | false |
| `skill_not_invocable` | no live-selected persona offers the invoked skill (809-813) | false |
| `model_no_image_support`, `model_no_document_support` | the answering model cannot read the attachment (815-828) | false |
| `fallback_no_attachment_support` | the model failed and its backup cannot read the attachment (819-821, 860-866) | **true** |
| `routing_error` | the routing call named no selected persona (830-833) | **true** |
| `llm_transient` | the model stayed unavailable after its retry and backup (835-838) | **true** |
| `model_output_limit` | every model of the list ran out of output room before writing anything (pydantic-ai's "token limit exceeded before any response was generated"), after one retry each. The detail is fixed: "The model ran out of room before it could answer. Try again." | **true** |
| `model_output_retries` | every model of the list kept replying with text where a tool call was required, or - on a text-output call - with an empty or thinking-only reply (not an output validator's rejection, not schema-invalid output-tool arguments: those stay `internal_error`) until pydantic-ai's output retries (`llm_models.output_retries`) ran out, after one retry on each (the one retry is shared with `model_output_limit`). A Continue that hits it gets the same code. The detail is fixed and never carries the model's text: "The model did not give a usable answer. Try again." | **true** |
| `content_filtered` | the provider's content filter stopped the answer, which is never regenerated (840-850) | false |
| `answer_interrupted` | the answer dropped mid-stream and its one regeneration failed too (852-858) | **true** |
| `model_refused` | the model's provider refused the request permanently (a 4xx such as 401/402/403/404: billing, key, access, unknown model) and no backup answered. The detail is generic and never carries the provider's text: "The AI model couldn't answer: its provider refused the request. If this keeps happening, contact your administrator." | **true** |
| `context_too_long` | the provider rejected the request as longer than the model's context window (`context_length_exceeded`), and no backup answered. "This conversation is too long for the AI model. Start a new conversation, or ask your administrator for a model with a larger context." | false |
| `no_skills` | the invoked skill is not available at run time (868-873) | false |
| `oauth_transient_error` | a token refresh failed for now (875-877) | **true** |
| `oauth_consent_error` | consent was needed but could not be started (908-915) | false |
| `oauth_server_not_found` | consent was needed for a server that no longer exists (916-918) | false |
| `tool_error` | a per-user server refused the user's credential, or an MCP or wrapper call failed (939-955) | false |
| `stopped` | the user pressed Stop between or during tool calls, or while the prompt waited in the queue. Detail "You stopped this turn.". `can_continue` is true when tool calls were kept (a call in flight at Stop is kept as "result unknown", never sent again); the client shows a neutral line, not the error colour (`Turn.stopped`) | **true** |
| `internal_error` | anything else (961-964) | **true** (false once the answer was stored) |

A failure after the answer was stored (for example while its tool images
are stored) sends the `error`, `retryable: false`, and then the `response`.
The client ends the turn on the `error` and drops the `response`, which
arrives with no turn in flight (`chat.py:1025-1059`, `useChatEngine.ts:771-772`).

A client that disconnects mid-turn no longer ends it: the turn
goes on, stores its answer or error and writes its audit row; the frames it
would have received go to whichever sockets are watching the conversation.

### `needs_consent` and `needs_credential`

These are pauses, not errors. No reply is stored and no `turn_error` row is
written. Both are queued as closing frames and get the retry fields from
`_pause_frame` (`chat.py:665-674`, `879-937`).

`NeedsConsentFrame` (`backend/api/schemas/chat.py:103-125`):

| Field | Type | Client use |
| --- | --- | --- |
| `mcp_server_id` | UUID | the declined-consent store key, `POST /api/oauth/mcp/{id}/declined` |
| `mcp_server_name` | string | the copy |
| `reason` | `initial`, `renewal` or `insufficient_scope` | the popup status copy and the cancelled label |
| `authorize_url` | string | opened in a popup |
| `state` | string | not read by the web client |
| `turn_id` | string | |
| `user_message_id` | UUID | the resend's `retry_of` |
| `retryable` | bool, always true | not read; a pause can always be resumed |
| `wrote_tools` | string[] | when not empty, no automatic resend |
| `skills_changed` | bool (default false) | as on `response`: the turn wrote a skill before it paused; the client refetches its skills and personas. Same field on `NeedsCredentialFrame` |

`NeedsCredentialFrame` (`backend/api/schemas/chat.py:128-140`) has the same
fields, with `credential_scheme` (`bearer`, `basic` or `header`) in place of
`reason`, `authorize_url` and `state`. The client renders a credential form:
one field, or a username and a password for `basic`.

The client stores `user_message_id` and `wrote_tools` on the turn and in
`lastUserMessageIdRef` / `pauseWroteToolsRef` (`useChatEngine.ts:774-791`).
The round trips are drawn in [scenario 5](#5-consent-then-the-automatic-resend)
and [scenario 6](#6-a-credential-prompt).

### `title_updated`

`backend/services/_conversations_title_generator.py:99-108`.

| Field | Type |
| --- | --- |
| `conversation_id` | UUID |
| `title` | string, at most 80 characters |

A background task generates the title. It runs when a successful turn
leaves the conversation with exactly two messages and no title
(`chat.py:749-752`), and only if a title model is configured
(`_conversations_title_generator.py:49-53`). The client refreshes the
sidebar. With Detailed view on, it also adds a system note "Title
generated: "…"" after the last turn (`useChatEngine.ts:659-677`).

## Detached turns

A chat turn is a task of the server's **turn runner**, not of the socket that
sent the prompt (ARCHITECTURE.md "Detached chat turns"). A socket is a
subscriber: it receives a turn's frames while it watches the conversation, and
closing it never cancels anything. The prompt's own socket is subscribed from
the start; another socket of the same user subscribes by sending `watch`.

### Client to server

Sent with `ChatConnection.sendRaw`; none starts a turn. Models: `WatchFrame`
and `StopFrame` (`backend/api/schemas/chat.py`).

| Frame | Fields | Effect |
| --- | --- | --- |
| `watch` | `conversation_id` | Subscribes this socket to the conversation's live frames (ownership is checked; another user's id is ignored). The engine sends it on every open of the socket and every change of the open conversation (a conversation that does not exist yet has nothing to watch: its first prompt subscribes the socket). The server answers with a `turn_state` frame - from this process's runner if the turn runs here, else from the database (a turn queued or running on **another process** has a fresh heartbeat) - and, if the turn is paused on a `tool_limit_prompt` or a `user_choice_prompt` (read from the database, so also after a restart), with that frame again |
| `unwatch` | `conversation_id` | Ends the subscription (the engine sends it when the open conversation changes). A closed socket is unsubscribed by the server |
| `stop` | `conversation_id` | Cancels the conversation's queued or running turn (any socket of its owner, watching or not, **on any process**: a turn that runs elsewhere is reached over the bus and the answer awaited for up to 2 s). A PAUSED turn has no task: it ends as a Stop between calls (`error` `stopped`, Continue and Retry, then `turn_state` `idle`, to every watcher). The outcome arrives as the turn's closing frame (below). When nothing runs the server answers with a `turn_state` frame (`idle`, or `paused` for a paused turn) |
| `tool_limit_reply` | `request_id`, `continue`, `conversation_id` | The answer to a paused turn's question (it needs no running task and may come from **any** socket of the user, on any process); the first answer wins |
| `user_choice_reply` | `request_id`, `answer`, `other_text`, `declined`, `conversation_id` | The answer to (or Skip of) a paused turn's `ask_user` question; validated against the stored question, owner only, the first answer wins |

### `turn_state`

`TurnStateFrame`: `{type: "turn_state", conversation_id, status, wait_reason, turn_id, user_message_id, text}`.

| `status` | Meaning |
| --- | --- |
| `queued` | The prompt is stored and waits for a slot. `wait_reason` is `capacity` (every slot of every chat runner is taken: `CHAT_RUNNER_CONCURRENCY` each) `user_limit` (the user's other conversations fill `system_config.chat_user_running_turns_limit`) or `no_runner` (no chat runner is alive - computed from the database; the prompt stays queued until one starts). The bubble says "Waiting to start…" / "Waiting for your other conversations to finish" / "Waiting for the server to start your turn" (`Turn.waiting`) |
| `running` | The turn runs. `turn_id` is the id its frames carry (the client's `client_turn_id` when the sender gave one; it is stored on the prompt as `messages.turn_frame_id`, so a process that did not start the turn answers with it too). `text` is the answer text streamed so far: exactly what a client following from the start has on screen - the concatenated `text_chunk`s since the turn began or its last `stream_reset`, never a held-back pre-tool preamble or a consulted persona's text. The process running the turn keeps it in memory (`_Turn.text_so_far`, nothing stored); a process that does not run the turn asks the owner over the bus (control op `snapshot`, below) and sends `""` when the owner does not answer within `BUS_CONTROL_ACK_TIMEOUT_SECONDS` (2 s; a dead owner or a turn between attempts: "… is working…" and then the answer, as). `text` is empty for `queued`. The bubble says "… is working…" until there is text |
| `paused` | The turn holds no task and waits: `wait_reason` `tool_limit` — for the employee's answer to the soft-limit question (the `tool_limit_prompt` frame, stored, no time limit; Continue / Stop here), or `desktop` — for the CollHive desktop app ("Needs your desktop — open the CollHive desktop app to continue"; Stop only; it resumes by itself when the user's desktop announces itself). or `user_choice` — for the employee's answer to an `ask_user` question (the `user_choice_prompt` frame, stored; Submit / Skip; it expires after 24 hours and resumes as if skipped). A new prompt counts as Stop. Sent when the turn pauses and in answer to `watch` (from the database: also after a restart) |
| `idle` | Nothing is queued or running on this server for the conversation: it just ended, or none ever ran. A turn that stored an answer or error sent that frame first; a Stop that was refused or lost the race to the answer is followed by the finished answer, not by an error |

Sent to a socket in answer to its `watch`, and to every subscriber when the
turn queues, starts and ends. A follower that has not seen the turn's closing
frame (it attached late) re-reads the conversation on `idle`.

### How a client follows a turn

1. Opening a conversation (or a reconnect) reads it: `ConversationDetail.active_turn`
   (`{status, wait_reason, turn_id, user_message_id, chain_step, question, choice}`, null when none; `chain_step` is the persona step of a chained turn in flight, 0 for the first) says whether
   **any process** of the server has a turn queued or running for it (this process's runner, else the database's prompt state and heartbeat), or the database holds it PAUSED (`status = paused`, `wait_reason` `tool_limit | desktop | user_choice`, `question` the stored soft-limit question, `choice` the stored `ask_user` question), and the latest prompt's
   `retry.turn_status` (`queued | running | paused | ended`) is the stored state.
2. If `active_turn` is set, `buildHydratedTurns(messages, now, active_turn)` makes the
   turn live again: a new prompt turns its own turn `pending` (`Turn.attached`,
   `Turn.waiting` while queued, `id = active_turn.turn_id`); a ↻ Retry or Continue
   of a failed prompt adds its attempt under it; a Continue of a cut-off
   answer (no `user_message_id`) reopens that answer. When the latest reply is a finished
   answer, the running turn is the next persona's step only if its `chain_step` is past
   that answer's step; otherwise it is the attempt that wrote the answer, still finishing
   (the server reports a turn until its task has ended), and it is left undrawn - never a PAUSED turn, which holds no task and is always drawn - drawn, it
   would show the answer twice. The client remembers it and reads the conversation again on
   the conversation's next `turn_state` `idle`. The engine's current turn is
   then the adopted turn, so its frames render (`text_chunk` and the rest carry its `turn_id`).
3. A `turn_state` frame with nothing live on this client (the turn started after the
   read) makes the engine read the conversation again, which carries `active_turn`.
4. The closing frame (`response`, `error`, `needs_consent`, `needs_credential`) ends it
   as for any turn.

### The text-so-far request (`snapshot`)

A bus control op on the conversation's channel, like Stop: `request_conv(user, conv, {"op": "snapshot", "turn_id"}, BUS_CONTROL_ACK_TIMEOUT_SECONDS)`, one attempt (`TurnRunner.ask_text`). It is sent by `_state_frames` (the answer to `watch`) only when the database says a turn is **running** on another process. The owner (`InProcessTurnRunner._on_conv_control`) replies `{turn_id, text}` only when it runs that conversation's running turn and the `turn_id` matches; otherwise it stays silent. A timeout, or a reply naming another turn, gives `text: ""`. Like every frame the request and the reply are sealed with the owner's key (`FrameBus._build`), and a reply larger than one notification goes through `bus_payloads`: the answer text is never on the bus in plaintext. A silent owner delays that socket's `watch` answer by up to the 2 s timeout.

### Stop

A Stop only cancels a turn **while the model run is going** (or while it is queued). Once the run has returned or failed the turn is *finishing* - it only stores its outcome - and a `stop` is refused (answered with `turn_state`); the client simply receives the finished answer, stored once, with its audit row. A Stop requested in the very instant the run returns is withdrawn. Text a model response streamed before a tool call (a long preamble) is that tool round's, not the answer: a Stop before the call's checkpoint is a stop between calls.

The composer's Stop button (`stopTurn`, shown while the latest turn is `pending`)
sends `stop`. What is kept (ARCHITECTURE.md): **while writing** the answer, a
`response` frame with `cut_off: true` and `cut_off_reason: "stopped"` whose
`content` is the partial text (Continue is `continue_of`, Retry); **between
or during tool calls, or queued**, an `error` frame with `code: "stopped"`,
`retryable: true`, and `can_continue` when tool calls were kept (Continue is
#`resume_of`). A Stop during a Continue that has written text appends it to
the same answer (`response`, `cut_off_reason: "stopped"`); with none, an `error`
`stopped` and the answer unchanged (shown with no error line). When the stop reached a call in a workspace sandbox with background processes, both frames carry `workspace_daemons_restarted: true` and the bubble adds one quiet line.

## The user channel

Every chat socket of a user is subscribed to **that user** on connect (the turn
runner's registry keyed by user, `TurnRunner.subscribe_user`), whichever
conversation it watches. The server publishes the frames below on it
(`TurnRunner.publish_user`, `backend/turns/frames.py`). They concern the
sidebar and never the turn on screen: the engine hands them to the host's
`onUserChannelFrame` and does nothing else with them. They carry **ids, the
activity and a title - never message content**, are delivered to the **owner's
sockets only**, and never hold a turn up: each socket has its own bounded
outbox, and one that is slow, dead or full is dropped. Models:
`ConversationActivityFrame` and the others in `backend/api/schemas/chat.py`.

| Frame | Fields | When |
| --- | --- | --- |
| `conversation_activity` | `conversation_id`, `activity` (`busy \| needs_input \| ready \| failed \| stopped`, or null) | On every transition of a conversation's turn: queued or running (`busy`: the same dot for both), paused (`needs_input`), resumed (`busy`), ended (`ready`, `failed`, `stopped`); Stop on a paused turn and a new prompt that stops one (`stopped`); also after a Continue |
| `conversation_seen` | `conversation_id` | The owner has seen the conversation's latest reply (below). Other devices clear its **end** dot (`ready`, `failed`, `stopped`); a `busy` or `needs_input` dot stays |
| `conversation_added` | `conversation_id` | A turn created a conversation (the sidebar fetches it). Not `conversation_created`, which is the sending socket's own first-turn frame |
| `conversation_renamed` | `conversation_id`, `title` | The owner renamed it (`PATCH /api/conversations/{id}`) |
| `conversation_title_updated` | `conversation_id`, `title` | Its generated title is ready (beside the sending socket's `title_updated`) |
| `conversation_deleted` | `conversation_id` | Deleted: one, all, or a group |
| `automation_run_state` | `instance_id`, `run_id`, `status` | One of the owner's automation runs started (`running`) or finished (any terminal status). Published after the commit that makes the row visible (`_automations_engine.announce_run_states`, a one-shot SQLAlchemy `after_commit` hook on the session); a rollback does not cancel the hook - it fires at the next commit of the same session if that session lives on, and never if the session is closed after the rollback. Sent by whichever process runs the automation or reaps it (the reaper announces each stale run it closes as `error`): a `worker` with the scheduler or housekeeping role installs a send-only bus (`start_send_only_bus`: no LISTEN connection, `pg_notify` only), so the owner's open chat on any web process hears it. Ids and status only. The Dashboard reads again on it; the sidebar ignores it |

### `conversation_seen` (client to server)

`{type: "conversation_seen", conversation_id}` sets the conversation's seen
marker (`conversations.last_seen_message_id`) to its latest reply (its latest message once the turn is settled, which covers a turn that ended with no reply) -
scoped to its owner; a conversation that is not the caller's changes and sends
nothing - and is broadcast to every socket of the user (the sender included).
`POST /api/conversations/{id}/seen` (204, 404 for somebody else's) does the same
for a client whose socket is down. Clients send it when the user **opens** a
conversation and when a turn **ends in the conversation on screen while the page
is visible** (Page Visibility API on web and desktop, `AppState` on mobile), and
when a page with such a conversation open becomes visible again; never while
hidden.

### Branch (REST, no frame)

`POST /api/conversations/{id}/branch` with `{message_id}` forks a conversation at one of its answers into a new one (see ARCHITECTURE.md §Branching a conversation at an answer). It is a plain request: no frame announces the new conversation (the client re-reads its list and opens it), and the original conversation, its turns and its frames are untouched.

### The dot after a reload

`ConversationSummary.activity` carries the same five values on the listing
(`GET /api/conversations`, the sidebar groups and their pages), derived from the
database (the latest prompt's `turn_status` / `turn_wait_reason`, its latest
reply and the seen marker; ARCHITECTURE.md "The user channel, sidebar dots and
the seen marker"), so a reload, another device or a restart shows the same dot.
A client that reconnects reads the list again: the frames sent while its socket
was down are gone.

## The bus

The server's processes reach each other in real time through one interface
(`backend/bus/`, Postgres LISTEN/NOTIFY; ARCHITECTURE.md "The bus"). What a
client sees:

- **Every frame travels the same way.** A turn's frames, the user channel and
  the control messages are published on the bus - to sockets of the same
  process too - and come back to each process's sockets once, in order. So a
  socket on any process that watches a conversation receives the frames of a
  turn that runs on another, and the user channel (the dots) is live across
  processes. The wire between a socket and the server is unchanged except for
  the frames below.
- **`resync`** (`ResyncFrame`, `{type: "resync", conversation_id}`, server to
  client). The server cannot vouch for the stream: its bus connection dropped and
  came back, or a frame of a turn arrived out of sequence (a sequence number
  gap). `conversation_id` names the conversation whose stream has the gap; null
  on the user channel. The client re-reads what it shows: the open conversation
  (`GET /api/conversations/{id}`, whose `active_turn` is the database's - when
  the frame names it, or names none) and the conversation list with its dots
  (`onResync`). It does not try to repair the stream, and shows nothing for the
  frame itself.
- **`turn_alive`** (`TurnAliveFrame`, `{type: "turn_alive", conversation_id, turn_id}`,
  server to client). A heartbeat of the process running the turn, every 30 s. The
  client shows nothing for it; it only proves the turn lives. A client that follows a
  turn it did not start (a second device, a reload, a tab on another backend copy)
  and has received **no frame at all** for `TURN_SILENCE_REREAD_MS` (80 s) re-reads
  the conversation: if the process running the turn died, that read ends the attempt
  on the server (its checkpoint kept) and the turn shows Continue / Retry, as the
  #  Old poll once did. A turn this client started and streams is never re-read for
  silence, and a `resync` never re-reads over it either.
- **`text_chunk.offset`** (above). `turn_state.text` was always empty, which fills it with the text so far.
- **The poll is gone.** A turn "working on another device or tab" is
  followed live (its frames arrive over the bus); the client no longer re-reads
  every 30 s. What remains is one catch-up: when the app regains focus (the
  window's `focus`, mobile's `AppState` becoming `active`) the open conversation
  is read again, unless a turn this client started is in flight.
- **Stop and the second prompt are the server's, on any process.** A `stop` from
  a socket on another process than the turn's is answered like any (the turn's
  closing frames reach both). A second prompt for a conversation whose turn
  runs on another process is refused with `turn_in_progress`.
- **The local relay** (`local_dispatch_request` / `local_dispatch_result`) is
  unchanged on the wire to the desktop: the process holding the desktop's socket
  forwards a request that arrives over the bus and answers over it. No desktop
  anywhere pauses the turn (`turn_state` `paused`, `wait_reason` `desktop`).

## Scenarios

In every diagram, `C` is the web chat (chat-core, chat-ui) and `B` the
backend. `T` stands for the turn id the client created and sent as
`client_turn_id`. Detailed view is off unless a scenario says otherwise.
The amber bands are model calls.

### 1. A plain answer

An existing conversation with one selected persona and no tool call.

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model

    Note over C: handleSend adds a pending turn T
    C->>B: chat frame message, conversation_id, client_turn_id T, detailed_view false
    Note over B: re-auth, checks, store the user message
    B-->>C: routed persona_id, persona_name, persona_icon_url
    Note over C: persona pill
    rect rgba(245, 158, 11, 0.18)
    B->>L: the persona's run
    L-->>B: answer deltas
    end
    B-->>C: text_chunk T (one per delta)
    Note over C: bubble fills, working placeholder gone
    Note over B: store the answer, write the audit row
    B-->>C: response T, content, clarification false
    Note over C: status done, input enabled
```

With one persona and no invoked skill, there is no routing call
(`supervisor.py:412-414`). A chat policy, when one applies, is checked first
(`supervisor.py:337-384`). A refusal ends the turn with only a `response`
whose `content` is the policy's refusal message. No `routed` and no
`text_chunk` are sent.

### 2. A routed answer (two or more personas)

The first message of a new conversation, with two personas picked.

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Models

    C->>B: chat frame message, persona_ids A and B, client_turn_id T
    Note over B: validate the selection, create the conversation
    B-->>C: conversation_created conversation_id, personas
    Note over C: picker cleared, selection kept from the frame
    rect rgba(245, 158, 11, 0.18)
    B->>L: routing on the Supervisor model
    L-->>B: route A, or clarify
    end
    alt routed to A
        B-->>C: routed persona A
        rect rgba(245, 158, 11, 0.18)
        B->>L: A's run
        end
        B-->>C: text_chunk T
        B-->>C: response T
    else clarify
        B-->>C: response T, content is the question, clarification true
        Note over C: question mark on the bubble, no persona pill
    end
```

Routing happens only with two or more selected personas and no invoked
skill (`supervisor.py:415-462`). The pick is checked again against the live
selection. A persona that dropped out in between ends the turn with
`error` `rbac_denied` (`supervisor.py:446-460`). The next message answers
the clarifying question. The server keeps the question pending and frames
the reply with it (`chat.py:600-612`).

### Chained turns (two or more personas answer one message)

With two or more personas selected and the admin cap above 1 (`chat_max_personas_per_turn`), the turn is a sequence of **steps**. Each step is a complete answer under its own `turn_id` and stored as its own assistant message (`chain_step` on `MessageOut`: absent on the first, ≥ 1 on later ones).

```mermaid
sequenceDiagram
    participant C as Web chat
    participant B as Backend
    C->>B: chat frame message
    B-->>C: routed A, text_chunk T, response T
    Note over B: the router is asked: done, or another persona?
    B-->>C: chain_step T2, step 1, user_message_id
    B-->>C: progress T2, routing_next
    B-->>C: routed B, text_chunk T2, response T2
    Note over B: asked again, the router says done
    B-->>C: chain_step T3, step 2
    B-->>C: chain_done T3
```

- The prompt's claim is kept from step to step; the turn is "running" on the server for the whole chain. `routed`, `text_chunk`, `progress`, the pause prompts and the final `response` / `error` of a step all carry that step's `turn_id`; a pause ends the step's task as ever, and its answer resumes the same step (same `turn_id`).
- `chain_step` is the first frame of a step ≥ 1 (a Retry of a failed step sends none: the client opened its attempt itself). A client that did not send the turn follows the same frames; one that reloads mid-chain finds the running step as the conversation's `active_turn` and shows it as a new bubble when the latest reply is a finished answer (a retry attempt follows an error or cut-off reply).
- `chain_done` closes a `chain_step` that turned out to have no persona to run; the router saying `done` is the normal end of most chains.
- On reload the stored replies rebuild the bubbles: a reply whose `chain_step` exceeds every step seen so far under the prompt is a chained bubble, one with the same or a lower step is a retry variant.

### 3. An invoked `/` skill

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model

    Note over C: the user picks a skill in the slash picker, the chip shows
    C->>B: chat frame message, conversation_id, skill_id S, client_turn_id T
    Note over C: the chip clears, the skill lasts this one turn
    alt a selected persona offers S
        Note over B: no routing call, even with several personas
        B-->>C: routed the first selected persona offering S
        rect rgba(245, 158, 11, 0.18)
        B->>L: run with the persona's tools, S's tools and S's instructions
        end
        B-->>C: text_chunk T
        B-->>C: response T
    else no selected persona offers S
        B-->>C: error T skill_not_invocable, retryable false
    end
```

The skill is resolved in `supervisor.py:403-411`. Under Detailed view the
`group_routed` trace carries `reason: skill_invoked` and the `skill_id`. A
call to one of the skill's declared tools traces `skill_selected`, and a
call to one of the persona's own tools traces `tool_selected`. The client
remembers the skill on the turn (`Turn.skillId`), so a resend or a ↻ Retry
sends it again (`useChatEngine.ts:1131`, `1203`).

### 4. A tool call, Detailed view on and off

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model
    participant M as MCP server

    C->>B: chat frame client_turn_id T, detailed_view true or false
    alt Detailed view on
        B-->>C: trace_event rbac_check
    end
    B-->>C: routed
    alt Detailed view on
        B-->>C: trace_event group_routed
    end
    rect rgba(245, 158, 11, 0.18)
    B->>L: the persona's tool loop
    L-->>B: call this tool
    end
    alt Detailed view on
        B-->>C: trace_event tool_selected, rbac_check, identity_proxied, tool_called
    end
    B->>M: tool call with the user's own credential
    M-->>B: result
    alt Detailed view on
        B-->>C: trace_event tool_result
    end
    rect rgba(245, 158, 11, 0.18)
    B->>L: the result
    L-->>B: the answer
    end
    B-->>C: text_chunk T
    alt Detailed view on
        B-->>C: trace_event response_synthesized
    end
    B-->>C: tool_image T (when the result held images)
    B-->>C: response T
```

With Detailed view on, `TracePanel` lists each step live and collapses
when the turn ends. It hides `identity_proxied` and `response_synthesized`.
With it off, the employee sees only the persona pill, "… is working…", and
then the answer. The order of the per-call events is `tool_selected` (or
`skill_selected`), then `rbac_check`, both after the access check
(`groups/base.py:3316-3325`, `3033-3042`), then `identity_proxied` and
`tool_called`, then `tool_result` (`groups/base.py:3941`, `4050`, `2698`).

### 5. Consent, then the automatic resend

The tool's MCP server needs the user's OAuth consent.

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant P as Popup
    participant B as Backend

    C->>B: chat frame client_turn_id T1
    Note over B: the identity proxy has no token, a consent request is stored
    B-->>C: needs_consent T1, authorize_url, user_message_id U, wrote_tools
    Note over C: status needs_consent, input disabled
    C->>P: open authorize_url
    P->>B: GET /api/oauth/mcp/server/callback
    Note over B: code exchanged, result kept unclaimed, no token stored
    B-->>P: 303 to /api/oauth/mcp/server/done#collhive_claim=H
    P-->>C: postMessage collhive-oauth-callback, claim_handle H, to CollHive origins only
    C->>B: POST /api/oauth/consents/claim, handle H
    B-->>C: 200, the token stored as this user's, or 400 consent_claim_invalid
    alt claim refused
        Note over C: consent_declined, Couldn't finish connecting to X, with the inline Connect button
    else success, wrote_tools empty, under 60 s since the popup opened
        Note over C: turn T1 removed, retrySend adds turn T2
        C->>B: chat frame message, conversation_id, retry_of U, client_turn_id T2
        Note over B: no new user message, the stored text and files are reused
        B-->>C: routed, text_chunk T2, response T2
    else success, but wrote_tools not empty, or 60 s or more
        Note over C: consent_declined, Connected to X. Ask again to continue, with Retry
    else popup closed or failed
        C->>B: POST /api/oauth/mcp/server/declined
        Note over C: consent_declined with an inline Connect button
    end
```

`handleNeedsConsent` (`useChatEngine.ts:971-1072`) and `retrySend`
(`useChatEngine.ts:1080-1114`) drive this. The 60 seconds are counted from
the moment the popup opens (`popupStart`, `useChatEngine.ts:995`, `1019-1025`).
A paused turn that had already dispatched a write is never resent
automatically, because the resend would run the write again.

the popup protocol carries a one-time claim handle. The done
page first strips the handle from its own URL, then posts `{type:
"collhive-oauth-callback", success, server_id, claim_handle}` to its opener,
once per CollHive origin and never to `*`; the adapter's popup loop (the
shared `openOAuthPopupAndAwaitHandle`, also the admin portal's) accepts it
only from the callback's own origin (the authorize URL's `redirect_uri`) and
for this server (`readOAuthCallbackMessage`), and the
engine claims it (`finishOAuthConsent`, `POST /api/oauth/consents/claim`)
before anything else. Nothing is stored until that claim succeeds, and it
succeeds only for the user who started the consent. A refused claim — or a
success message with no handle — is not a decline: nothing is marked
declined, no `declined` POST is sent, and the turn keeps its inline Connect
button with "Couldn't finish connecting to X. …". Desktop and mobile get the
same handle from a URL fragment (`claimHandleFromUrl`) instead of a
postMessage; see ARCHITECTURE.md, "Binding the consent to its initiator".
No WebSocket frame changed.

A server the user declined earlier (stored in `localStorage`,
`adapter.ts:103-117`) skips the popup. The turn goes straight to
`consent_declined` with an inline "Connect X" button
(`useChatEngine.ts:974-983`). Clicking it clears the decline and resends,
unless the pause wrote (`handleInlineConnect`, `useChatEngine.ts:1261-1286`).
A blocked popup ends the turn as an `error` with the browser's message.
The automatic resend's turn is a fresh turn with its own user bubble, not
an `isRetry` turn.

### 6. A credential prompt

The tool's server needs the user's own key (a per-user static credential).

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend

    C->>B: chat frame client_turn_id T1
    B-->>C: needs_credential T1, credential_scheme, user_message_id U, wrote_tools
    Note over C: status needs_credential, credential form, input disabled
    C->>B: PUT /api/me/tokens/server_id with the credential in the body
    B-->>C: 204
    alt wrote_tools empty
        Note over C: turn T1 removed, retrySend adds turn T2
        C->>B: chat frame retry_of U, client_turn_id T2
        B-->>C: routed, text_chunk T2, response T2
    else wrote_tools not empty
        Note over C: Connected to X. Ask again to continue, with Retry
    end
```

`submitCredential` (`useChatEngine.ts:1317-1359`). A failed save keeps the
form open with the error message. Dismissing the form ends the turn as
`error` "Connection cancelled." (`useChatEngine.ts:1362-1369`).

### 7. A model hiccup, recovered

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model
    participant K as Backup model

    C->>B: chat frame client_turn_id T
    B-->>C: routed
    rect rgba(245, 158, 11, 0.18)
    B->>L: the persona's run
    L-->>B: 503
    end
    B-->>C: recovery event_type llm_retrying
    Note over C: Model busy, retrying
    rect rgba(245, 158, 11, 0.18)
    B->>L: retry (per the model's policy)
    L-->>B: 503
    end
    B-->>C: recovery event_type llm_fallback
    Note over C: Switched to the backup model
    rect rgba(245, 158, 11, 0.18)
    B->>K: the same run on the backup
    end
    B-->>C: text_chunk T, response T
    Note over C: the line stays as a quiet note above the answer
```

`recovery` is always sent. With Detailed view on, the `llm_fallback`
`recovery` frame also names the backup (`model_name`, so the line reads
"Switched to the backup model (<name>)"), and the matching `trace_event`
rows (`llm_retrying`, `llm_fallback`) carry the model names and status
codes too. If the backup also fails, the turn ends with `error`
`llm_transient`, `retryable: true` (`chat.py:835-838`). Retry and backup
apply only before the final answer has streamed its first chunk. After
that, [scenario 8](#8-a-mid-stream-drop-then-regeneration) applies.

### 8. A mid-stream drop, then regeneration

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model

    C->>B: chat frame client_turn_id T
    B-->>C: routed
    B-->>C: text_chunk T (part of the answer)
    L--xB: the connection to the model drops
    B-->>C: stream_reset T, reason connection_dropped, model backup
    Note over C: streamed text discarded, regenerating line shown
    alt Detailed view on
        B-->>C: trace_event llm_stream_regenerated
    end
    rect rgba(245, 158, 11, 0.18)
    B->>L: one tools-free call on the backup, or the same model
    end
    alt the regeneration succeeds
        B-->>C: text_chunk T (the answer again)
        B-->>C: response T
        Note over C: quiet note, Regenerated after a dropped connection
    else the regeneration fails too
        B-->>C: error T answer_interrupted, retryable true
        Note over C: error line and Retry under whatever was streamed again
    end
```

`regenerate_final_answer` (`llm.py:687-758`). The regeneration re-runs no
tool: it rewrites the answer from the results the turn already gathered.
There is never a second `stream_reset`. On reload, the quiet note is
rebuilt from the stored `llm_stream_regenerated` row (`useChatEngine.ts:164-211`).
A failed regeneration stores only the error text, never the partial answer.

### 9. A failed turn, then ↻ Retry

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend

    C->>B: chat frame client_turn_id T1
    Note over B: the prompt is stored as U, a write tool runs, then the model fails
    B-->>C: error T1 llm_transient, retryable true, wrote_tools create_order Inventory, user_message_id U
    Note over C: error line and Retry on the latest turn
    alt wrote_tools not empty
        Note over C: first click asks inline, This turn already ran create_order. Retry anyway
        Note over C: Cancel puts Retry back and sends nothing
    end
    Note over C: retryTurn adds turn T2 with isRetry, no second user bubble
    C->>B: chat frame message, conversation_id, retry_of U, skill_id if any, client_turn_id T2
    alt U is the latest unanswered prompt
        Note over B: no new user message, history stops before U
        B-->>C: routed, text_chunk T2, response T2
    else not allowed any more
        B-->>C: error retry_not_allowed, no turn_id
    end
```

`retryTurn` (`useChatEngine.ts:1196-1238`) and `RetryControl`
(`packages/chat-ui/src/components/RetryControl.tsx`). ↻ Retry shows only on
the latest turn. It is disabled, not hidden, while any turn is pending. It
also shows on a turn left at "Connected to X. Ask again to continue."
(`retry.ts::canOfferRetry`). The failed turn stays above as the record.
After a reload, the same control comes from `MessageOut.retry`
([above](#rebuilding-turns-from-stored-messages)).

**Continue instead of Retry.** When the failed turn had made tool
calls, the `error` frame carries `can_continue: true` and the bubble offers
**Continue** before ↻ Retry:

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend

    C->>B: chat frame client_turn_id T1
    Note over B: the prompt is stored as U, two tools run, then the model call fails
    Note over B: the two calls and the results the model was sent are stored, encrypted, on the error reply
    B-->>C: error T1 internal_error, retryable true, can_continue true, user_message_id U
    Note over C: error line, Continue and Retry. No write confirm on Continue
    C->>B: chat frame message empty, conversation_id, resume_of U, client_turn_id T2
    alt U is the latest unanswered prompt with a stored set
        Note over B: claim U like a retry. turn_resumed. The stored calls are replayed as tool messages, none dispatched again
        B-->>C: routed, text_chunk T2, response T2
        Note over B: the stored set is dropped once the prompt is answered
    else not allowed any more
        B-->>C: error resume_not_allowed, no turn_id
    end
```

`resumeTurn` (`useChatEngine.ts`) adds turn T2 with `isRetry`, like a retry.
A Continue that fails again stores the combined set (the earlier calls plus
the new ones) on its own error reply, and its `error` frame carries
`can_continue` again. The new turn streams, finishes and reloads like any
other attempt.

### 10. A repeat-call guard turn

The model calls the same tool with the same arguments again.

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model
    participant M as MCP server

    C->>B: chat frame client_turn_id T, detailed_view true
    B-->>C: trace_event rbac_check, routed, trace_event group_routed
    L-->>B: call get_report with x
    B-->>C: trace_event tool_selected, rbac_check, identity_proxied, tool_called
    B->>M: get_report with x
    B-->>C: trace_event tool_result
    L-->>B: call get_report with x again
    B-->>C: trace_event tool_selected, rbac_check
    B-->>C: trace_event tool_call_deduplicated action replayed, repeat 2
    Note over B: nothing dispatched, the earlier result is replayed to the model
    L-->>B: call get_report with x a third time
    B-->>C: trace_event tool_selected, rbac_check
    B-->>C: trace_event tool_call_deduplicated action ended_loop, repeat 3
    Note over B: the loop ends, one tools-free call answers from the results
    B-->>C: text_chunk T, response T
```

The guard runs only after the access check (`groups/base.py:2575-2582`).
It writes no `identity_proxied`, `tool_called` or `tool_result`
(`groups/base.py:2739-2830`). An identical call to an explicitly mutating
tool is `refused`, not replayed. The `REPEAT_CALL_ENDS_LOOP_AT`-th (3rd)
identical call ends the loop (`groups/base.py:1837-1870`). The trace line
reads "Repeated call — reused the earlier result: …", "Repeated write not
run again: …", or "Repeated call — answering from the results so far: …"
(`TracePanel.tsx:125-133`). With Detailed view off, the employee sees an
ordinary answer.

### 11. The first message, then the auto-title

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Title model

    C->>B: chat frame message, persona_ids, client_turn_id T
    B-->>C: conversation_created conversation_id, personas
    Note over C: selected conversation set, detail fetch skipped
    C->>B: GET /api/conversations (sidebar refresh)
    B-->>C: routed, text_chunk T
    B-->>C: response T
    C->>B: GET /api/conversations (sidebar refresh)
    Note over B: two messages and no title, a background task starts
    rect rgba(245, 158, 11, 0.18)
    B->>L: the first message and the answer, 500 characters each
    end
    B-->>C: title_updated conversation_id, title
    C->>B: GET /api/conversations (sidebar refresh)
    Note over C: with Detailed view on, a system note Title generated
```

The title is generated only after a successful turn. A first prompt that
fails stores an error reply as the second message, and the title condition
(`message_count == 2`, `chat.py:749`) is then never met on a later turn.

### 12. Debug payloads

```mermaid
sequenceDiagram
    autonumber
    participant C as Web chat
    participant B as Backend
    participant L as Model

    C->>B: GET /api/auth/web/me
    B-->>C: can_debug true
    Note over C: DEBUG switch shown in the header
    Note over C: switch on, so wantsDebug is true
    C->>B: chat frame debug true, detailed_view false, client_turn_id T
    Note over B: grant and request, so debug_mode_ctx is set
    B-->>C: trace_event rbac_check (every event streams with debug)
    B-->>C: routed, trace_event group_routed
    B-->>C: trace_event llm_request_payload
    rect rgba(245, 158, 11, 0.18)
    B->>L: the persona's run
    end
    B-->>C: trace_event llm_response_payload
    B-->>C: text_chunk T, response T
    Note over C: one collapsible block per payload, with Copy
```

Debug is decided per turn, from the frame's `debug` and the user's
freshly loaded `debug_enabled` (`chat.py:449-457`). Flipping the switch
applies to the next message with no reconnect. Revoking the grant stops it
on the next turn. Every model **request** sends one `llm_request_payload`,
built by `TrackedModel` (`backend/activity/tracked_model.py`) from the
messages and `ModelRequestParameters` pydantic-ai hands it, so a tool loop of
three requests sends three, and a streamed request sends one too. The run
helpers in `llm.py` open the capture only for a debug turn
(`_request_capture_scope`); with debug off nothing is built. A run sends one
`llm_response_payload` for the attempt that succeeds, and a call that fails
sends no response payload. A re-run after a failure continues the run's
`call_index`; a move to the backup model is a run of its own, labelled
`role: "backup"` with its `backup_position`. Neither payload is stored, so a
reload shows none.

The request payload's fields:

| Field | Meaning |
|---|---|
| `agent_purpose`, `actor` | What the call is for (`tool_loop`, `route`, `synthesise`, ...) and who made it |
| `model_name`, `model_display_name`, `provider` | The provider's identifier, the admin's name for the model, and its provider |
| `role`, `backup_position` | `primary` or `backup` (its place in the backup list) |
| `call_index` | 1-based number of the request within its run helper call |
| `final_answer` | The call's purpose can write the employee's answer; the client marks the newest such call |
| `system_prompt` | The newest request's instructions plus any system prompt part, as sent. `null` when none: `system_prompt_missing` is `none` (nothing was sent) or `unreadable` (it could not be read), never an empty string |
| `tools`, `output_tools` | `[{name, description, parameters_json_schema}]`: the tool definitions CollHive passed to the model. A provider adapter may adjust them on the wire (OpenAI's strict mode, for one) |
| `history` | The messages before this run's own prompt, one entry per part: `user`, `assistant`, `thinking`, `tool_call` (with `args`), `tool_return` (with `tool_name`), `retry_feedback` (with `tool_name` when it answers a call). Converted by `messages_to_debug`, the converter the response payload uses; a reply or tool result longer than 500 characters is cut and carries `chars`, its full length |
| `message` | This run's own prompt (an attachment shows as `[image: type]`) |
| `after_message` | The run's own steps since that prompt (the model's tool calls, their results, retry feedback), same entry shape |
| `sizes` | `characters` sent, `estimated_tokens` (at the history's characters-per-token ratio), `chars_per_token`, `context_window`, `answer_reserve` and `room_tokens` (`null` when the model's window is not recorded) |

The Studio Assistant's secret scrub walks the whole payload, so a value typed
by the admin is removed from every field above.

The payload blocks render when `can_debug` and the switch are both true,
whatever the Detailed view setting (`MessageBubble.tsx:307-364`,
`ChatScreen.tsx:1034`). `TracePanel` still needs Detailed view.

## The state of one turn

`Turn` is defined in `packages/chat-core/src/types.ts:107-185`. Its
`status` is one of `pending`, `done`, `error`, `needs_consent`,
`consent_declined` or `needs_credential`. There is no separate "streaming"
status: a streaming turn is `pending` with a non-empty `responseText`.

```mermaid
stateDiagram-v2
    [*] --> pending: send, resend or Retry
    pending --> pending: routed, consult, recovery, trace_event, text_chunk, stream_reset, tool_limit_prompt, user_choice_prompt, tool_image
    pending --> done: response
    pending --> error: error frame
    pending --> needs_consent: needs_consent, popup opens
    pending --> consent_declined: needs_consent for a server declined before
    pending --> needs_credential: needs_credential
    pending --> error: reconnect re-read, the server allows Retry
    pending --> done: reconnect re-read, still running elsewhere, stillRunning
    needs_consent --> removed: consented, no writes, under 60 s
    needs_consent --> consent_declined: consented with writes or late, or popup closed
    needs_consent --> error: popup blocked
    needs_credential --> removed: credential saved, no writes
    needs_credential --> consent_declined: credential saved, with writes
    needs_credential --> error: form dismissed
    removed --> [*]: a new turn is sent with retry_of
    error --> [*]: Retry adds a new isRetry turn
    consent_declined --> [*]: Connect or Retry sends a new turn
    done --> [*]
```

| Status | Set by | Renders (`MessageBubble.tsx`) |
| --- | --- | --- |
| `pending` | `handleSend`, `retrySend`, `retryTurn`, or a re-read that finds the turn still running on the server (`active_turn`, : `Turn.attached`, followed live). Left only by a frame below, or by a re-read | The user bubble, unless `isRetry`. "… is working…" until text, a regeneration note or Detailed view shows (211-215). The streamed `responseText`. The live trace under Detailed view. Blocks sending |
| `done` | `response`, or a reload or the reconnect re-read | The answer, the tool images, a "?" mark for a clarification. "No response." if the answer and trace are empty (453-461) |
| `error` | `error`, a blocked popup, a dismissed credential form, or a reload (a reply with `is_error`, or the latest prompt with `retry.allowed`) | `errorDetail` in the error colour, under any text already streamed. ↻ Retry when it can be offered (434-444) |
| `needs_consent` | `needs_consent` | "Connecting to X…" popup status (`ConsentPopupStatus`). Blocks sending |
| `consent_declined` | a declined or late consent, or a credential saved after a write | With `consentState.type` still `needs_consent` (declined before, or the popup was closed): "X is not connected…" and a **Connect X** button (264-271). With `consentState.type === "consent_declined"` (connected, not resent): the muted line "Connected to X. Ask again to continue." and ↻ Retry (273-289) |
| `needs_credential` | `needs_credential` | `CredentialForm`. Blocks sending |

**After a reconnect** the re-read rebuilds every turn from the server
(`useChatEngine.ts:441-460`; it clears the turn in flight and re-enables
input at `454-456`). A turn that was pending when the socket dropped comes
back as its stored prompt: `error` with "No answer was received for this
message." and ↻ Retry when `MessageOut.retry.allowed`, or `done` with
`stillRunning` ("Still working on this — reload to check.") when the
server says it `may_be_running`. A paused turn comes back the same way,
since a pause stores no reply.

Other fields on the turn:

| Field | Set by | Renders |
| --- | --- | --- |
| `persona` | `routed`; on reload `group_routed` | the persona pill |
| `consult` | `consult`; on reload `persona_consulted` | the handoff divider |
| `recovery`, `recoveryModel` | `recovery` (`model_name`); on reload the last `llm_retrying`/`llm_fallback` (`to_model_display_name`) | "Model busy — retrying…" or "Switched to the backup model" — "(<name>)" added while details are shown — then the quiet note (chat-core `recovery.ts::recoveryNote`; `RecoveryLine.tsx` in chat-ui and mobile) |
| `retryWait` | `recovery` on `llm_retrying` (`wait_ms`, `attempt`, `max_attempts`, `model_name`): `{attempt, maxAttempts, waitMs, deadline = receipt + wait_ms, modelName?}`; a later frame replaces it; the first `text_chunk` after it marks it `ended: true` (the countdown stops; the line's facts and its announced text stay); cleared by an `llm_fallback` frame, `response` and `error`; never set on reload or the reconnect re-read, or from a frame without `wait_ms`, or from a frame whose `turn_id` names another turn | "Model busy — retrying in 1 min 20 s" (details off), the attempt line with "— retrying in …" (details shown); `RecoveryLine.tsx` in chat-ui and mobile |
| `toolLimitPrompt` | `tool_limit_prompt` or `active_turn.question` on reload; cleared by `answerToolLimitPrompt`, when the turn goes on, or by `response` / `error`; no time limit | "The assistant has made N tool calls for this answer. Continue?" with **Continue** / **Stop here** |
| `userChoicePrompt` | `user_choice_prompt` or `active_turn.choice` on reload; cleared by `answerUserChoice`, when the turn goes on (`turn_state` not `paused`), or by `response` / `error`; expires server-side after 24 hours | the `ask_user` card: the question as a `fieldset` legend, a radio group (checkboxes when `multiple`) with each option's description, an "Other" row with a text field when `allowOther`, **Submit** and **Skip** (`UserChoicePrompt.tsx`; mobile's own) |
| `userChoices` | the employee's own answer (`answerUserChoice`), replaced by `response.user_choices`; on reload `MessageOut.user_choices` | collapsed cards under the answer and its files: the question, then "You chose: …" or "No answer, skipped" (`UserChoiceSummary.tsx`) |
| `pausedFor` | `turn_state` `paused` / `active_turn`: `tool_limit`, `desktop` or `user_choice`; cleared when the turn goes on or ends | with `desktop`: "Needs your desktop — open the CollHive desktop app to continue" and Stop; with `tool_limit`: the question above; with `user_choice`: the card above |
| `regenerating`, `regenerationReason` | `stream_reset`; on reload `llm_stream_regenerated` | the regeneration line (`regeneration.ts::regenerationNote`). None after a failed regeneration |
| `isRetry` | `retryTurn`; on reload, every reply to a prompt after its first | no user bubble (`MessageBubble.tsx:93-95`) |
| `userMessageId`, `retryable`, `wroteTools`, `skillId` | the `error` and pause frames, the send, or `MessageOut` | what ↻ Retry sends and whether it warns first |
| `stillRunning` | a reload or the reconnect re-read (`retry.may_be_running`) | "Still working on this — reload to check." and no Retry |
| `toolImages`, `userAttachments` | `tool_image` and the send; on reload `MessageOut.images` | inline images, or file chips for documents |
| `files` | `response.files`; on reload the reply's `MessageOut.files` | download chips directly under the answer text, before the question cards |
| `userFiles` | the send (the uploaded sandbox-only files); on reload the user message's `MessageOut.files` | download chips on the user bubble |
| `suggestedPrompt` | `response.suggested_prompt`; on reload the latest reply's `MessageOut.suggested_prompt` | the empty composer's ghost text; the engine offers it (`suggestedPrompt`) only while this is the last turn and done |
| `saveAsSuggestion` | `response.save_as_suggestion`; on reload the latest reply's `MessageOut.save_as_suggestion` | the chip under the answer; shown on the latest done turn only. `acceptSaveAs(turnId)` sends its request as a new message, `dismissSaveAs(turnId)` PATCHes the message and clears it |

## Where to read the code

| Part | File |
| --- | --- |
| The socket, authentication, the turn's checks, every frame the backend sends | `backend/api/chat.py` |
| One turn at a time, the router's crash frame | `backend/api/ws_router.py` |
| Frame models, `ChatIncomingMessage` | `backend/api/schemas/chat.py` |
| `ERROR_CODE_RETRYABLE`, `STREAM_TEXT_HOLDBACK_CHARS`, `CLIENT_TURN_ID_MAX_LEN` | `backend/constants.py` |
| `text_chunk` streaming, `stream_reset`, recovery and debug trace events | `backend/agents/llm.py` |
| Trace events of a persona's run, the repeat-call guard, `wrote_tools` | `backend/agents/groups/base.py` |
| The trace stream callback | `backend/telemetry/writer.py` |
| `ConversationDetail`, `MessageOut`, `MessageRetryOut` | `backend/schemas/conversations.py`, `backend/services/conversations.py`, `backend/services/_conversations_persistence.py` |
| `title_updated` | `backend/services/_conversations_title_generator.py` |
| `/api/auth/web/me`, the session cookie | `backend/api/auth_web.py`, `backend/auth/session.py` |
| The socket on the client, the chat frame | `packages/api-client/src/chat.ts`, `packages/api-client/src/types.ts` |
| Frame handling, the turn's state, retry, resend, reconnect, reload | `packages/chat-core/src/useChatEngine.ts`, `packages/chat-core/src/types.ts`, `packages/chat-core/src/retry.ts`, `packages/chat-core/src/regeneration.ts` |
| Rendering | `packages/chat-ui/src/components/ChatScreen.tsx`, `MessageBubble.tsx`, `RetryControl.tsx`, `TracePanel.tsx` |
| The web shell: cookie redirect, adapter, branding | `apps/web/src/proxy.ts`, `apps/web/src/adapter.ts`, `apps/web/src/lib/branding.ts` |

The rules behind these frames are in [ARCHITECTURE.md](../../ARCHITECTURE.md):
"The Subagents" (failed turns and `retry_of`, regeneration), "Transparency
& Detailed View", "The debug grant", "End-to-end Just-in-Time Consent Flow"
and "Conversation Persistence". The interaction design is in
[UX.md](../../UX.md): "Chat — model recovery and ↻ Retry" and
"Chat — Regenerating a dropped answer".
