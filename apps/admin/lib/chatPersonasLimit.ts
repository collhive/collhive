/**
 * The System page's "Personas per turn" field: `system_config.chat_max_personas_per_turn`.
 * The server is authoritative (`backend/services/system_config.py::validate_chat_max_personas_per_turn`,
 * the patch model's bounds and migration 0214's CHECK); this mirrors its rule so the admin sees a
 * problem as they type, and Save is held back until it is fixed.
 */

/** Mirrors `backend/constants.py::CHAT_MAX_PERSONAS_PER_TURN_MIN`. */
export const CHAT_PERSONAS_LIMIT_MIN = 1;
/** Mirrors `backend/constants.py::CHAT_MAX_PERSONAS_PER_TURN_MAX`. */
export const CHAT_PERSONAS_LIMIT_MAX = 10;

export const CHAT_PERSONAS_LIMIT_RANGE = `Enter a whole number from ${CHAT_PERSONAS_LIMIT_MIN} to ${CHAT_PERSONAS_LIMIT_MAX}.`;

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function chatPersonasLimitError(value: number | null | undefined): string | undefined {
  if (
    value == null ||
    !Number.isInteger(value) ||
    value < CHAT_PERSONAS_LIMIT_MIN ||
    value > CHAT_PERSONAS_LIMIT_MAX
  ) {
    return CHAT_PERSONAS_LIMIT_RANGE;
  }
  return undefined;
}

/** The draft value for what the number input holds (`""` while empty). */
export function chatPersonasLimitFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
