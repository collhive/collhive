import type { ChatIncomingMessage } from "@collhive/types";
import type { ChatConnection, ChatHandlers, ChatSendOptions, ClientConfig } from "./types";

export function connectChat(config: ClientConfig, handlers: ChatHandlers): ChatConnection {
  const base = config.baseUrl
    .replace(/\/$/, "")
    .replace(/^https?/, (p) => (p === "https" ? "wss" : "ws"));
  const token = config.getToken();
  const csrf = config.getCsrfToken?.();
  // A bearer token goes in the FIRST FRAME, never in the URL (a URL is written to access logs).
  // The web app's cookie session sends only the CSRF value, which is no credential on its own.
  const qs = !token && csrf ? `?csrf=${encodeURIComponent(csrf)}` : "";
  // No `?debug=`: debug is requested per turn, in the frame.
  const ws = new WebSocket(`${base}/ws/chat${qs}`);

  ws.onopen = () => {
    if (token) ws.send(JSON.stringify({ type: "auth", token }));
    handlers.onOpen?.();
  };
  ws.onerror = (e) => handlers.onError?.(e);
  ws.onclose = (e) => handlers.onClose?.(e);
  ws.onmessage = (e) => {
    try {
      handlers.onFrame(JSON.parse(e.data as string));
    } catch {
      // ignore malformed frame
    }
  };

  return {
    send(
      message: string,
      detailedView = false,
      conversationId?: string,
      personaIds?: string[],
      skillId?: string,
      clientTurnId?: string,
      options?: ChatSendOptions
    ) {
      const payload: ChatIncomingMessage = { message, detailed_view: detailedView };
      if (conversationId) payload.conversation_id = conversationId;
      // Persona selection is meaningful only on the first
      // turn — the server ignores it once a conversation_id is present, so
      // only send it in that case (no point sending dead weight otherwise).
      if (!conversationId && personaIds && personaIds.length > 0) {
        payload.persona_ids = personaIds;
      }
      // An invoked skill lasts one turn — sent on any turn.
      if (skillId) payload.skill_id = skillId;
      // Echoed back as `turn_id` on this turn's frames.
      if (clientTurnId) payload.client_turn_id = clientTurnId;
      // This turn's debug request — the server gates it on the
      // caller's debug grant.
      if (options?.debug) payload.debug = true;
      // Re-run the stored prompt with this id: the server reuses
      // its text and stored attachments and stores no new message.
      if (options?.retryOf) payload.retry_of = options.retryOf;
      // Finish a cut-off answer: the stored message to append to.
      if (options?.continueOf) payload.continue_of = options.continueOf;
      // The save-as chip's send leaves the saved draft alone.
      if (options?.keepDraft) payload.keep_draft = true;
      // Continue a failed turn from its stored tool calls: the
      // stored prompt, like `retry_of`.
      if (options?.resumeOf) payload.resume_of = options.resumeOf;
      // Files uploaded first through the HTTP route: the
      // server binds the caller's own pending uploads to this message.
      if (options?.attachmentIds && options.attachmentIds.length > 0) {
        payload.attachment_ids = options.attachmentIds;
      }
      ws.send(JSON.stringify(payload));
    },
    sendRaw(frame: Record<string, unknown>) {
      ws.send(JSON.stringify(frame));
    },
    close() {
      ws.close();
    },
  };
}
