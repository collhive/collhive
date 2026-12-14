import { useCallback, useState } from "react";

/**
 * A drop-in replacement for `useState<boolean>` that persists the value to
 * localStorage under `key` and re-applies it on mount. Used for admin UI
 * collapse/hide toggles (nav sidebar, MCP Assistant panel, list panels) so a
 * hidden panel stays hidden across reloads.
 *
 * SSR-safe: on the server (no `window`) it falls back to `defaultValue` and
 * never touches storage. Persisted as "1" / "0".
 */
export function usePersistedBoolean(
  key: string,
  defaultValue = false
): [boolean, (next: boolean | ((prev: boolean) => boolean)) => void] {
  const [value, setValue] = useState<boolean>(() => {
    if (typeof window === "undefined") return defaultValue;
    const stored = window.localStorage.getItem(key);
    return stored === null ? defaultValue : stored === "1";
  });

  const setPersisted = useCallback(
    (next: boolean | ((prev: boolean) => boolean)) => {
      setValue((prev) => {
        const resolved = typeof next === "function" ? next(prev) : next;
        if (typeof window !== "undefined") {
          window.localStorage.setItem(key, resolved ? "1" : "0");
        }
        return resolved;
      });
    },
    [key]
  );

  return [value, setPersisted];
}
