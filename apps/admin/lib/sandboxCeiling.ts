/**
 * The System page's "Maximum running sandboxes (all environments)" field
 *`system_config.environment_max_sandboxes_total`.
 * The server is authoritative (`backend/services/system_config.py::
 * validate_environment_max_sandboxes_total`, the patch model's bounds and
 * migration 0135's CHECK); this mirrors its rule so the admin sees a
 * problem as they type, and Save is held back until it is fixed.
 */

/** Mirrors `backend/constants.py::ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN`. */
export const SANDBOX_CEILING_MIN = 1;
/** Mirrors `backend/constants.py::ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX`. */
export const SANDBOX_CEILING_MAX = 1000;

export const SANDBOX_CEILING_RANGE = `Enter a whole number from ${SANDBOX_CEILING_MIN} to ${SANDBOX_CEILING_MAX}.`;

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function sandboxCeilingError(value: number | null | undefined): string | undefined {
  if (
    value == null ||
    !Number.isInteger(value) ||
    value < SANDBOX_CEILING_MIN ||
    value > SANDBOX_CEILING_MAX
  ) {
    return SANDBOX_CEILING_RANGE;
  }
  return undefined;
}

/** The draft value for what the number input holds (`""` while empty). */
export function sandboxCeilingFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
