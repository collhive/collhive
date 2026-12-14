import type { AgentAction } from "@collhive/types";

export interface AdminTraceEvent {
  event_type: string;
  sequence: number;
  actor: string;
  payload: Record<string, unknown> | null;
}

/** What a mutating tool is about to do, as a table. */
export interface ConfirmDetails {
  columns: string[];
  rows: string[][];
  notes: string[];
}

export interface PendingConfirm {
  requestId: string;
  tool: string;
  arguments: Record<string, unknown>;
  details?: ConfirmDetails;
}

/** A file of the Assistant's conversation: one the admin attached to a message,
 * or one a tool produced for them. The bytes stay on the server: a chip downloads by `id`. */
export interface AdminFileChip {
  id: string;
  /** The `<attachment:N>` token the model refers to it by. */
  token: string;
  name: string;
  size: number;
  contentType: string;
  /** Past its day of retention: the chip stays, the file is gone. */
  expired?: boolean;
}

export interface AdminTurn {
  id: string;
  userText: string;
  responseText: string;
  status: "pending" | "done" | "error";
  /** The answer ended on the model's output limit (shown with a note, no Continue). */
  cutOff?: boolean;
  /** Why (`length` | `context_window`): picks the note's wording. */
  cutOffReason?: "length" | "context_window";
  errorDetail?: string | null;
  actions?: AgentAction[];
  traceEvents: AdminTraceEvent[];
  pendingConfirm?: PendingConfirm;
  /** Files the admin attached to this turn's message. */
  userFiles?: AdminFileChip[];
  /** Files a tool produced during this turn (downloads under the answer). */
  files?: AdminFileChip[];
}
