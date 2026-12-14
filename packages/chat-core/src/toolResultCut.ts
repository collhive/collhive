import type { ModelCutPayload, ToolResultCompactedPayload } from "@collhive/types";

/**
 * The Detailed view's marker for a tool result that was cut
 * before the model saw it. One copy for web, desktop and mobile. The trace row
 * keeps the full result; this is only its size note ("sent to the model cut to
 * N KB of M KB", 1 KB = 1024 characters). The payload carries sizes, never
 * text, so a redacted result stays redacted.
 */

function kb(chars: number): string {
  return `${(chars / 1024).toFixed(1)} KB`;
}

/** "sent to the model cut to 15.9 KB of 1031.2 KB", or null when the result
 * was sent whole (no marker on the row). */
export function describeModelCut(cut: Partial<ModelCutPayload> | null | undefined): string | null {
  if (!cut || typeof cut.sent_chars !== "number" || typeof cut.full_chars !== "number") {
    return null;
  }
  return `sent to the model cut to ${kb(cut.sent_chars)} of ${kb(cut.full_chars)}`;
}

/** "Compacted the output of `inspect.py` (12.0 KB, already read)": the
 * Detailed view line for a `tool_result_compacted` row. A name and
 * a size - the payload holds no text of the result. */
export function describeToolResultCompacted(
  payload: Partial<ToolResultCompactedPayload> | null | undefined
): string {
  const tool = payload?.tool ? ` of \`${payload.tool}\`` : "";
  const size = typeof payload?.full_chars === "number" ? `${kb(payload.full_chars)}, ` : "";
  return `Compacted the output${tool} (${size}already read)`;
}

/** The Detailed view line for a `tool_result` trace row. */
export function describeToolResult(
  payload: { model_cut?: Partial<ModelCutPayload> | null } | null | undefined
): string {
  const note = describeModelCut(payload?.model_cut);
  return note ? `Tool result received — ${note}` : "Tool result received";
}
