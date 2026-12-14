import type { Turn } from "./types";

/**
 * The note a turn shows when its answer dropped mid-stream and
 * was regenerated (`Turn.regenerating`, from the `stream_reset` frame or the
 * stored `llm_stream_regenerated` trace row on reload). One copy for web,
 * desktop and mobile.
 *
 * - `live`: the turn is pending and the regenerated text has not started —
 *   the note stands in place of the discarded partial text.
 * - quiet (`live: false`): once the regenerated text streams, and after the
 *   answer — "Regenerated after …" above it.
 * - none: no regeneration, or the turn did not end with an answer (a failed
 *   regeneration shows the error line and ↻ Retry instead).
 */
export function regenerationNote(
  turn: Pick<Turn, "regenerating" | "regenerationReason" | "status" | "responseText">
): { text: string; live: boolean } | null {
  if (!turn.regenerating) return null;
  const modelError = turn.regenerationReason === "model_error";
  if (turn.status === "pending" && !turn.responseText) {
    return {
      text: modelError
        ? "↻ The model failed mid-answer — regenerating…"
        : `↻ Connection dropped — regenerating the answer (${turn.regenerating} model)…`,
      live: true,
    };
  }
  if (turn.status === "pending" || turn.status === "done") {
    return {
      text: modelError
        ? "Regenerated after a model error"
        : "Regenerated after a dropped connection",
      live: false,
    };
  }
  return null;
}
