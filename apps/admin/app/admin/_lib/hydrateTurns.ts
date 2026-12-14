import type { AgentAction } from "@collhive/types";
import type { AdminFileChip, AdminTraceEvent, AdminTurn } from "./adminTurn";

interface StoredFile {
  id: string;
  token: string;
  name: string;
  size: number;
  content_type: string;
  direction: string;
  expired?: boolean;
}

interface StoredMessage {
  id: string;
  role: string;
  content: string;
  agent_actions: Record<string, unknown>[] | null;
  trace_events: Record<string, unknown>[] | null;
  files?: StoredFile[];
}

export function chipOf(f: StoredFile): AdminFileChip {
  return {
    id: f.id,
    token: f.token,
    name: f.name,
    size: f.size,
    contentType: f.content_type,
    ...(f.expired ? { expired: true } : {}),
  };
}

const chips = (files: StoredFile[] | undefined, direction: string): AdminFileChip[] | undefined => {
  const picked = (files ?? []).filter((f) => f.direction === direction).map(chipOf);
  return picked.length > 0 ? picked : undefined;
};

/**
 * The stored conversation as turns, by role and order: a prompt is a turn, and the
 * reply that follows it completes it. A prompt with no reply (a failed turn stores none) stays a
 * turn that shows as failed, as the live panel shows an error, and every later turn is kept. Files
 * show where they showed live: what the admin attached above the message, what a tool produced
 * under it (on a failed turn, the files it kept; on an answered one, those of the reply).
 */
export function hydrateTurns(messages: StoredMessage[]): AdminTurn[] {
  const turns: AdminTurn[] = [];
  let open: AdminTurn | null = null;
  for (const m of messages) {
    if (m.role === "user") {
      open = {
        id: m.id,
        userText: m.content,
        responseText: "",
        status: "error",
        errorDetail: "No reply was stored for this message.",
        traceEvents: [],
        userFiles: chips(m.files, "upload"),
        files: chips(m.files, "download"),
      };
      turns.push(open);
    } else if (m.role === "assistant" && open) {
      open.responseText = m.content;
      open.status = "done";
      open.errorDetail = undefined;
      open.traceEvents = (m.trace_events as AdminTraceEvent[] | null) ?? [];
      open.actions = (m.agent_actions as AgentAction[] | null) ?? undefined;
      open.files = [...(open.files ?? []), ...(chips(m.files, "download") ?? [])];
      if (open.files.length === 0) open.files = undefined;
      open = null;
    }
  }
  return turns;
}
