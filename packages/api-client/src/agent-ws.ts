import type {
  AdminAgentConnection,
  AdminAgentConnectionHandlers,
  ClientConfig,
  ConfirmDetails,
} from "./types";

/**
 * Open a persistent WebSocket connection to the admin MCP assistant
 * (`/ws/admin/agent`). Replaces the old one-shot SSE
 * `POST /api/admin/agent` stream — one socket carries many turns, mirroring
 * `connectChat` (`./chat.ts`) for the employee chat WS.
 *
 * Auth: bearer token only (the admin portal never uses the web app's cookie
 * session), sent as the first frame `{"type":"auth","token":...}` — never in the
 * URL, which servers and proxies log. Mirrors `connectChat`'s token branch.
 */
export function connectAdminAgent(
  config: ClientConfig,
  handlers: AdminAgentConnectionHandlers
): AdminAgentConnection {
  const base = config.baseUrl
    .replace(/\/$/, "")
    .replace(/^https?/, (p) => (p === "https" ? "wss" : "ws"));
  const token = config.getToken();
  const ws = new WebSocket(`${base}/ws/admin/agent`);

  ws.onopen = () => {
    if (token) ws.send(JSON.stringify({ type: "auth", token }));
    handlers.onOpen?.();
  };
  ws.onerror = (e) => handlers.onSocketError?.(e);
  ws.onclose = (e) => handlers.onClose?.(e);
  ws.onmessage = (e) => {
    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(e.data as string) as Record<string, unknown>;
    } catch {
      return; // ignore malformed frame
    }

    switch (frame.type) {
      case "text":
        handlers.onText?.(frame.content as string, {
          cutOff: frame.cut_off === true,
          cutOffReason: frame.cut_off_reason === "context_window" ? "context_window" : "length",
        });
        break;
      case "action":
        handlers.onAction?.(frame);
        break;
      case "trace_event":
        handlers.onTraceEvent?.({
          event_type: frame.event_type as string,
          sequence: frame.sequence as number,
          actor: frame.actor as string,
          payload: (frame.payload as Record<string, unknown>) ?? null,
        });
        break;
      case "file":
        handlers.onFile?.({
          id: frame.id as string,
          token: frame.token as string,
          name: frame.name as string,
          content_type: frame.content_type as string,
          size: frame.size as number,
          direction: frame.direction as string,
        });
        break;
      case "done":
        handlers.onDone?.();
        break;
      case "error":
        handlers.onError?.(frame.detail as string);
        break;
      case "confirm_request":
        handlers.onConfirmRequest?.({
          request_id: frame.request_id as string,
          tool: frame.tool as string,
          arguments: (frame.arguments as Record<string, unknown>) ?? {},
          ...(frame.details ? { details: frame.details as ConfirmDetails } : {}),
        });
        break;
    }
  };

  return {
    sendPrompt(prompt, opts) {
      if (ws.readyState !== WebSocket.OPEN) {
        throw new Error("Studio Assistant connection is not open");
      }
      ws.send(
        JSON.stringify({
          type: "prompt",
          prompt,
          detailed: opts?.detailed ?? false,
          debug: opts?.debug ?? false,
          ...(opts?.fileIds?.length ? { file_ids: opts.fileIds } : {}),
        })
      );
    },
    sendConfirmReply(requestId, approved) {
      if (ws.readyState !== WebSocket.OPEN) return;
      ws.send(JSON.stringify({ type: "confirm_reply", request_id: requestId, approved }));
    },
    close() {
      ws.close();
    },
  };
}
