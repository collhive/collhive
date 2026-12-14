/**
 * The System page's "Running turns per user" field:
 * `system_config.chat_user_running_turns_limit`. The server is authoritative
 * (`backend/services/system_config.py::validate_chat_user_running_turns_limit`,
 * the patch model's bounds and migration 0153's CHECK); this mirrors its rule
 * so the admin sees a problem as they type, and Save is held back until it is
 * fixed.
 */

/** Mirrors `backend/constants.py::CHAT_USER_RUNNING_TURNS_LIMIT_MIN`. */
export const CHAT_TURN_LIMIT_MIN = 1;
/** Mirrors `backend/constants.py::CHAT_USER_RUNNING_TURNS_LIMIT_MAX`. */
export const CHAT_TURN_LIMIT_MAX = 100;

export const CHAT_TURN_LIMIT_RANGE = `Enter a whole number from ${CHAT_TURN_LIMIT_MIN} to ${CHAT_TURN_LIMIT_MAX}.`;

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function chatTurnLimitError(value: number | null | undefined): string | undefined {
  if (
    value == null ||
    !Number.isInteger(value) ||
    value < CHAT_TURN_LIMIT_MIN ||
    value > CHAT_TURN_LIMIT_MAX
  ) {
    return CHAT_TURN_LIMIT_RANGE;
  }
  return undefined;
}

/** The draft value for what the number input holds (`""` while empty). */
export function chatTurnLimitFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
