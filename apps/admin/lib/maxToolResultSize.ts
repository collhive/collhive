import type { ModelResponse } from "@collhive/types";

/**
 * Pure helpers behind the model form's "Max tool result size" field. The server is authoritative (`backend/services/llm_models.py`,
 * migration 0150's CHECK); these mirror its bounds so the admin sees a problem
 * as they type. The value is a number of CHARACTERS: how much of one tool
 * result is sent to the model that made the call (the full result stays in the
 * trace; the model can read the rest with `read_more`). Empty = automatic.
 */

/** Mirrors `backend/constants.py::TOOL_RESULT_CHARS_MIN`. */
export const MAX_TOOL_RESULT_CHARS_MIN = 1024;
/** Mirrors `backend/constants.py::TOOL_RESULT_CHARS_MAX`. */
export const MAX_TOOL_RESULT_CHARS_MAX = 4 * 1024 * 1024;

export const MAX_TOOL_RESULT_HELPER =
  "In characters: the most of one tool result sent to the model. A longer result is cut to its start and end, and the model can read the rest in pages. Empty = automatic: 5% of the model's context window, between 4,096 and 65,536 characters (16,384 when no context window is set). It must be smaller than the context window.";

export const MAX_TOOL_RESULT_RANGE_TEXT = `Enter a whole number from ${MAX_TOOL_RESULT_CHARS_MIN.toLocaleString("en-US")} to ${MAX_TOOL_RESULT_CHARS_MAX.toLocaleString("en-US")}, or leave it empty for automatic.`;

/** The draft (the number as typed) for a stored value. */
export function maxToolResultDraftOf(model: Pick<ModelResponse, "max_tool_result_chars">): string {
  return model.max_tool_result_chars != null ? String(model.max_tool_result_chars) : "";
}

/** The number a draft means: `null` for empty, `undefined` when it is not a
 * valid whole number in range. */
export function parseMaxToolResult(draft: string): number | null | undefined {
  const text = draft.trim();
  if (text === "") return null;
  if (!/^\d+$/.test(text)) return undefined;
  const n = Number(text);
  return n >= MAX_TOOL_RESULT_CHARS_MIN && n <= MAX_TOOL_RESULT_CHARS_MAX ? n : undefined;
}

/** The inline error for a draft, or undefined when it may be saved. */
export function validateMaxToolResult(draft: string): string | undefined {
  return parseMaxToolResult(draft) === undefined ? MAX_TOOL_RESULT_RANGE_TEXT : undefined;
}

/** For a create: the field only when a number is set (empty = omit). */
export function maxToolResultCreateBody(draft: string): { max_tool_result_chars?: number } {
  const n = parseMaxToolResult(draft);
  return typeof n === "number" ? { max_tool_result_chars: n } : {};
}

/** For a patch: the field only when it changed; emptying a stored value sends
 * an explicit `null`, which clears it back to automatic. */
export function maxToolResultPatchBody(
  draft: string,
  stored: Pick<ModelResponse, "max_tool_result_chars">
): { max_tool_result_chars?: number | null } {
  const n = parseMaxToolResult(draft);
  if (n === undefined || n === (stored.max_tool_result_chars ?? null)) return {};
  return { max_tool_result_chars: n };
}
