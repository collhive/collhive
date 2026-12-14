import type { ToolCallLimitError } from "@collhive/types";

/**
 * Pure helpers behind the persona Models panel's "Tool calls per answer"
 * group: the required failure limit (failed tool calls in a row
 * before the answer stops), the optional hard limit (empty = no limit), the
 * optional soft limit ("Ask to continue after", empty = never ask) and the
 * separate "Tool calls per automation step" limit (empty = no limit). The
 * server is authoritative (`backend/services/personas.py::
 * validate_tool_call_limits`, migration 0147's CHECKs); these mirror its rules
 * so the admin sees a problem as it types, and word each server refusal code
 * once — never with the server's text, as for the model setting
 * (`lib/modelList.ts`).
 */

/** Mirrors `backend/constants.py::DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT`. */
export const DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT = 50;
/** Mirrors `backend/constants.py::DEFAULT_TOOL_FAILURE_RETRY_LIMIT`. */
export const DEFAULT_TOOL_FAILURE_RETRY_LIMIT = 10;
/** Mirrors `backend/constants.py::TOOL_FAILURE_RETRY_LIMIT_MAX`. */
export const TOOL_FAILURE_RETRY_LIMIT_MAX = 100;
/** Mirrors `backend/constants.py::TOOL_CALL_HARD_LIMIT_MAX`. */
export const TOOL_CALL_HARD_LIMIT_MAX = 100;

/** The four inputs' text, as typed. Hard / soft / automation: empty = off (no
 * limit / never ask). `failure` is required: failed
 * tool calls in a row before the answer stops, never empty. */
export type ToolCallLimitsDraft = {
  hard: string;
  soft: string;
  automation: string;
  failure: string;
};

/** Inline errors, by input. */
export type ToolCallLimitErrors = {
  hard?: string;
  soft?: string;
  automation?: string;
  failure?: string;
};

/** The draft a persona's stored limits start from. `automation` absent (an
 * older row) is the default; `null` is off. */
export function limitsDraftOf(
  hard: number | null | undefined,
  soft: number | null | undefined,
  automation: number | null | undefined,
  failure: number | undefined = undefined
): ToolCallLimitsDraft {
  return {
    failure: String(failure ?? DEFAULT_TOOL_FAILURE_RETRY_LIMIT),
    hard: hard == null ? "" : String(hard),
    soft: soft == null ? "" : String(soft),
    automation:
      automation === undefined
        ? String(DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT)
        : automation === null
          ? ""
          : String(automation),
  };
}

const HARD_RANGE = `Enter a whole number from 1 to ${TOOL_CALL_HARD_LIMIT_MAX}, or leave it empty for no limit.`;
const AUTOMATION_RANGE = HARD_RANGE;
const FAILURE_RANGE = `Enter a whole number from 1 to ${TOOL_FAILURE_RETRY_LIMIT_MAX}.`;
const SOFT_RANGE = `Enter a whole number from 1 to ${TOOL_CALL_HARD_LIMIT_MAX}, or leave it empty to never ask.`;
const softNotBelow = (hard: string) =>
  `Ask after fewer tool calls than the hard limit${hard ? ` (${hard})` : ""}.`;

function wholeNumber(text: string): number | null {
  const trimmed = text.trim();
  return /^\d+$/.test(trimmed) ? Number(trimmed) : null;
}

function inRange(n: number | null): boolean {
  return n !== null && n >= 1 && n <= TOOL_CALL_HARD_LIMIT_MAX;
}

/** The problems with a draft, by input — `{}` when it may be saved. */
export function validateToolCallLimits(draft: ToolCallLimitsDraft): ToolCallLimitErrors {
  const errors: ToolCallLimitErrors = {};
  const hardSet = draft.hard.trim() !== "";
  const hard = wholeNumber(draft.hard);
  if (hardSet && !inRange(hard)) errors.hard = HARD_RANGE;
  if (draft.automation.trim() !== "" && !inRange(wholeNumber(draft.automation))) {
    errors.automation = AUTOMATION_RANGE;
  }
  const failure = wholeNumber(draft.failure);
  if (failure === null || failure < 1 || failure > TOOL_FAILURE_RETRY_LIMIT_MAX) {
    errors.failure = FAILURE_RANGE;
  }
  if (draft.soft.trim() === "") return errors;
  const soft = wholeNumber(draft.soft);
  if (!inRange(soft)) errors.soft = SOFT_RANGE;
  else if (hardSet && hard !== null && soft !== null && soft >= hard) {
    errors.soft = softNotBelow(draft.hard.trim());
  }
  return errors;
}

const REFUSAL_TEXT: Record<ToolCallLimitError["code"], string> = {
  hard_limit_out_of_range: HARD_RANGE,
  automation_limit_out_of_range: AUTOMATION_RANGE,
  failure_limit_out_of_range: FAILURE_RANGE,
  soft_limit_out_of_range: SOFT_RANGE,
  soft_limit_not_below_hard: softNotBelow(""),
};

/** A failed save's tool-call-limit refusal — a 422 whose `detail` is a
 * `ToolCallLimitError` with a known code — as an inline error under its
 * input, or null for anything else. */
export function toolCallLimitErrorOf(e: unknown): ToolCallLimitErrors | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object") return null;
  const { code, field } = detail as { code?: unknown; field?: unknown };
  if (typeof code !== "string" || !(code in REFUSAL_TEXT)) return null;
  const text = REFUSAL_TEXT[code as ToolCallLimitError["code"]];
  if (field === "tool_call_hard_limit") return { hard: text };
  if (field === "tool_call_soft_limit") return { soft: text };
  if (field === "automation_tool_call_hard_limit") return { automation: text };
  if (field === "tool_failure_retry_limit") return { failure: text };
  return null;
}
