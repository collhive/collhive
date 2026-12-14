/**
 * The Detailed view's line for a `service_call` trace
 * row. One copy for web, desktop and mobile. It names the tool, the service's
 * display name and the outcome in words; the row's admin part (the service's log
 * lines, a crash's message and traceback) never reaches a client, and this
 * function would not show it if it did. The one exception is a DEBUG turn's
 * `context.log` lines (`serviceCallDebugLogs`), which the server streams only to
 * a user with the debug grant.
 */

/** The `service_call` row's streamed payload (the admin part is never in it). */
export interface ServiceCallPayload {
  call_id?: string;
  service_id?: string;
  /** The service's display name. */
  service?: string;
  tool?: string;
  revision_id?: string | null;
  source_hash?: string | null;
  outcome?: string;
  duration_ms?: number;
  /** Only in a DEBUG turn's stream: the call's `context.log` lines. */
  debug?: { logs?: unknown; logs_dropped?: unknown };
}

const OUTCOME_WORDS: Record<string, string> = {
  ok: "completed",
  tool_error: "the service reported an error",
  credential_rejected: "your credential was refused",
  crash: "failed with an internal error",
  result_too_large: "result too large",
  timeout: "timed out",
  output_limit: "wrote too much output",
  sandbox_destroyed: "its sandbox was lost",
  start_failed: "could not start",
  busy: "service busy",
  refused: "no capacity to start",
  failed: "failed",
  files_refused: "its files were not delivered",
  cancelled: "stopped",
};

/**
 * The call's `context.log` lines, for a DEBUG user only: the
 * server puts them in the streamed row only while the turn is in DEBUG mode,
 * never stores them, and a reloaded conversation has none. Empty otherwise; a
 * non-string entry is dropped. A "N more lines were dropped" line ends the list
 * when the service wrote more than the shim kept.
 */
export function serviceCallDebugLogs(payload: ServiceCallPayload | null | undefined): string[] {
  const logs = payload?.debug?.logs;
  if (!Array.isArray(logs)) return [];
  const lines = logs.filter((line): line is string => typeof line === "string");
  const dropped = payload?.debug?.logs_dropped;
  if (typeof dropped === "number" && dropped > 0) {
    lines.push(`... ${dropped} more line${dropped === 1 ? "" : "s"} dropped`);
  }
  return lines;
}

/** "Service call: search on Files — completed". */
export function describeServiceCall(payload: ServiceCallPayload | null | undefined): string {
  const tool = payload?.tool || "a tool";
  const service = payload?.service;
  const subject = service ? `${tool} on ${service}` : tool;
  const outcome = payload?.outcome ? (OUTCOME_WORDS[payload.outcome] ?? "finished") : "finished";
  return `Service call: ${subject} — ${outcome}`;
}
