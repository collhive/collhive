import type { GraphValidationIssue } from "@collhive/types";

export interface Transport {
  fetch: (url: string, init?: RequestInit) => Promise<Response>;
}

export interface ClientConfig {
  /** Base URL of the CollHive backend, e.g. "https://collhive.acme.com". */
  baseUrl: string;
  /** Return the current bearer token, or null/undefined if unauthenticated. */
  getToken: () => string | null | undefined;
  /**
   * Return the web-session CSRF token for WebSocket upgrade (cookie-auth path).
   * Read from the non-HttpOnly `collhive_csrf` cookie. Not used when getToken() returns a value.
   */
  getCsrfToken?: () => string | null | undefined;
  /** Injected as X-CollHive-App-Version on every request (Electron only). */
  appVersion?: string;
  /** Called once when any request receives a 401. Should clear local auth state. */
  onUnauthorized?: () => void;
  /**
   * Awaited before every authenticated request (`noAuth` not passed) builds
   * its headers, so a caller whose client identity is stable across an
   * async auth bootstrap (localStorage read, token exchange, …) doesn't
   * need its OWN effect to re-run once that bootstrap resolves — the
   * request itself simply waits. Optional: shells whose
   * token is available synchronously at client-construction time have no
   * such gap and can omit it. Never awaited for `noAuth: true` calls (a
   * client's very first request is often the public tenant-config fetch
   * that must not block on auth at all).
   */
  waitForAuth?: () => Promise<void>;
  /** Override the HTTP transport. Defaults to globalThis.fetch. Electron uses an IPC proxy. */
  transport?: Transport;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly detail: string
  ) {
    super(`API error ${status}: ${detail}`);
    this.name = "ApiError";
  }
}

/**
 * Thrown by `saveAutomationGraph` when `PUT /api/automations/{id}/graph`
 * responds 422 (the server's `GraphValidationErrorResponse`). The
 * generic `ApiError.detail` is typed `string` (matching every other
 * endpoint's `{detail: string}` error shape) — this endpoint's 422 body is
 * `{detail: GraphValidationIssue[]}` instead, so `saveAutomationGraph`
 * detects that array shape and re-throws it as this typed error instead,
 * preserving each issue's `code`/`message`/`step_id`/`edge`/`path_id` for
 * the composer's 422 panel to pin to the right card/field.
 */
export class AutomationGraphValidationError extends Error {
  constructor(public readonly issues: GraphValidationIssue[]) {
    super(`Automation graph validation failed (${issues.length} issue(s))`);
    this.name = "AutomationGraphValidationError";
  }
}

/** A single trace event from the admin agent WebSocket turn. */
export interface AgentTraceEvent {
  event_type: string;
  sequence: number;
  actor: string;
  payload: Record<string, unknown> | null;
}

/** Handlers for frames received over the admin agent WebSocket (`/ws/admin/agent`). */
export interface AgentStreamHandlers {
  /**
   * The assistant's answer. `meta.cutOff`: it ended on the model's
   * output limit and is shown as written — the panel adds the note (the Admin
   * Assistant has no Continue).
   */
  onText?: (
    text: string,
    meta?: { cutOff: boolean; cutOffReason?: "length" | "context_window" }
  ) => void;
  onAction?: (action: Record<string, unknown>) => void;
  onTraceEvent?: (event: AgentTraceEvent) => void;
  onDone?: () => void;
  onError?: (detail: string) => void;
}

/** Lifecycle handlers for the admin agent WebSocket connection itself. */
/** What a mutating tool is about to do, as a table for the confirm card. */
export interface ConfirmDetails {
  columns: string[];
  rows: string[][];
  notes: string[];
}

/** A file a tool produced for the admin during a turn: a chip under the answer. */
export interface AdminAgentFileFrame {
  id: string;
  token: string;
  name: string;
  content_type: string;
  size: number;
  direction: string;
}

export interface AdminAgentConnectionHandlers extends AgentStreamHandlers {
  onOpen?: () => void;
  /** A file a tool produced this turn (an export, a file a Try it sent). */
  onFile?: (file: AdminAgentFileFrame) => void;
  onSocketError?: (event: Event) => void;
  onClose?: (event?: CloseEvent) => void;
  onConfirmRequest?: (req: {
    request_id: string;
    tool: string;
    arguments: Record<string, unknown>;
    details?: ConfirmDetails;
  }) => void;
}

/** A persistent connection to `/ws/admin/agent` — one socket, many turns. */
export interface AdminAgentConnection {
  /** Send one prompt frame. Throws if the socket is not currently open. */
  sendPrompt(
    prompt: string,
    opts?: {
      detailed?: boolean;
      debug?: boolean;
      /** Ids of files already uploaded (`uploadAdminAgentFile`) to send with this prompt. */
      fileIds?: string[];
    }
  ): void;
  /** Reply to a pending `confirm_request`. No-ops if the socket is not open. */
  sendConfirmReply(requestId: string, approved: boolean): void;
  close(): void;
}

/** Handlers for the WebSocket chat connection. */
export interface ChatHandlers {
  onFrame: (frame: unknown) => void;
  onOpen?: () => void;
  onError?: (event: Event) => void;
  onClose?: (event?: CloseEvent) => void;
}

/** Per-turn options for `ChatConnection.send` (the trailing argument). */
export interface ChatSendOptions {
  /**
   * Ask for this turn's debug payloads. Per turn, so the
   * DEBUG switch takes effect on the next message with no reconnect; the
   * server honours it only for a caller holding the debug grant. Sent
   * only when true.
   */
  debug?: boolean;
  /**
   * Re-run a stored prompt: the `user_message_id` the server
   * sent on the turn's `error` / `needs_consent` / `needs_credential`
   * frame. The server reuses that message's text and stored attachments
   * and stores no new user message; `attachmentIds` are ignored. Only the
   * conversation's latest, still unanswered user message may be retried
   * (else a `retry_not_allowed` error frame).
   */
  retryOf?: string;
  /**
   * Finish a cut-off answer: the stored assistant message's id
   * (the `response` frame's `message_id` / `MessageOut.id`). Send `message` as
   * an empty string; the server appends the continuation to that message and
   * answers with a `response` frame carrying the whole combined text. Only the
   * conversation's latest message, while it is cut off, may be continued (else
   * a `continue_not_allowed` error frame).
   */
  continueOf?: string;
  /** The save-as chip's send must not remove the conversation's saved draft. */
  keepDraft?: boolean;
  /**
   * Continue a failed turn from where it stopped: the
   * `user_message_id` of the `error` frame that carried `can_continue` (or
   * `MessageOut.id` of the prompt whose `retry.can_continue` is true). The
   * server replays the failed attempt's stored tool calls to the persona's
   * model - none runs again - and lets it carry on; it reuses the stored
   * prompt like `retryOf` (`attachmentIds` are ignored) and refuses, storing
   * nothing, with `resume_not_allowed` when the prompt may not be continued.
   */
  resumeOf?: string;
  /**
   * Ids of files uploaded through `uploadAttachment`: the
   * server binds them to this turn's user message. The only way a file
   * is sent (the inline base64 `attachments` frame field is retired).
   */
  attachmentIds?: string[];
}

export interface ChatConnection {
  send(
    message: string,
    detailedView?: boolean,
    conversationId?: string,
    /**
     * Persona selection. Meaningful ONLY on the
     * first turn of a conversation (i.e. when `conversationId` is not
     * supplied — the call that creates the conversation server-side); the
     * server silently ignores it on any later turn. Omit or pass an empty
     * array for "Automatic".
     */
    personaIds?: string[],
    /**
     * An explicitly invoked skill (the composer's `/`
     * picker). Lasts this one turn; sent on any turn, first or later. The
     * server refuses it (`skill_not_invocable`) when no persona the
     * conversation selects offers it.
     */
    skillId?: string,
    /**
     * The client's own id for this turn. The server echoes it
     * as `turn_id` on the turn's frames (`text_chunk`, `response`, …), so
     * streamed chunks can be matched to the turn in flight.
     */
    clientTurnId?: string,
    /**
     * Per-turn options — see `ChatSendOptions`.
     */
    options?: ChatSendOptions
  ): void;
  /** Send an arbitrary JSON frame over the WebSocket (e.g. local_dispatch_result). */
  sendRaw(frame: Record<string, unknown>): void;
  close(): void;
}
