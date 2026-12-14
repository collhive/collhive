/**
 * The System page's "Summary size" field:
 * `system_config.summary_max_tokens`. The server is authoritative
 * (`backend/services/system_config.py::validate_summary_max_tokens`, the patch
 * model's bound and migration 0169's CHECK); this mirrors its rule so the admin
 * sees a problem as they type, and Save is held back until it is fixed.
 */

/** Mirrors `backend/constants.py::SUMMARY_MAX_TOKENS_MAX` (the INTEGER column's ceiling). */
export const SUMMARY_LIMIT_MAX = 2_147_483_647;

export const SUMMARY_LIMIT_RANGE = "Enter a whole number greater than 0.";
export const SUMMARY_LIMIT_TOO_BIG = `Enter a number no larger than ${SUMMARY_LIMIT_MAX.toLocaleString("en-US")}.`;

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function summaryLimitError(value: number | null | undefined): string | undefined {
  if (value == null || !Number.isInteger(value) || value < 1) {
    return SUMMARY_LIMIT_RANGE;
  }
  if (value > SUMMARY_LIMIT_MAX) return SUMMARY_LIMIT_TOO_BIG;
  return undefined;
}

/** The draft value for what the number input holds (`""` while empty). */
export function summaryLimitFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
