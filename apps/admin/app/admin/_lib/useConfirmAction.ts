"use client";

import { useState } from "react";

/**
 * Shared busy/error state machine behind every single-action `ConfirmModal`
 * in this app — delete, remove, deactivate, reactivate (jscpd
 * close-out: ~10 near-identical hand-rolled `busy`/`error` state +
 * `try { await call(); onSuccess(); } catch { setError(...) } finally
 * { setBusy(false) }` blocks across `DeleteBlockModal`/`DeleteSkillModal`/
 * `DeleteGroupModal`/`DeleteBlueprintModal`/`RemoveLocalServerModal`/
 * `DeleteMcpServerModal`/`DeletePersonaModal`/`DeleteUserModal`/
 * `DeactivateUserModal`/`ReactivateUserModal`).
 *
 * Each caller supplies the actual API call (`action`) and, optionally, how
 * a caught error becomes the string shown (`mapError`) — most callers just
 * want `ApiError.message` (or a plain `Error.message`) with a static
 * fallback, which is the default; a few need a DIFFERENT fallback for one
 * specific status code, or a substring-matched friendlier message, which
 * is exactly what `mapError` is for (see e.g. `DeleteBlockModal.tsx`'s own
 * 409-specific fallback, or `DeleteMcpServerModal.tsx`'s "skill" substring
 * match — both preserved verbatim via their own `mapError`, not folded
 * into this shared default).
 */
export function useConfirmAction<T = void>(
  action: () => Promise<T>,
  options: {
    onSuccess: (result: T) => void;
    /** Shown when the caught error has no usable message of its own (and
     * `mapError` is not given, or itself falls through to this). */
    fallbackMessage: string;
    mapError?: (e: unknown) => string;
  }
) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      options.onSuccess(result);
    } catch (e) {
      setError(
        options.mapError
          ? options.mapError(e)
          : e instanceof Error
            ? e.message || options.fallbackMessage
            : options.fallbackMessage
      );
    } finally {
      setBusy(false);
    }
  }

  return { busy, error, confirm };
}
