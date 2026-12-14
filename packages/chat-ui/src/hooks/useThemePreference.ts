import {
  applyTheme,
  DEFAULT_THEME,
  prefersLightMedia,
  type ResolvedTheme,
  resolveTheme,
  type Theme,
  type ThemeStore,
} from "@collhive/brand/theme";
import { useCallback, useEffect, useState } from "react";

export interface UseThemePreferenceResult {
  /** The stored preference: "system" | "dark" | "light". */
  theme: Theme;
  /** What's actually rendered right now ("system" resolved against the live OS preference). */
  resolvedTheme: ResolvedTheme;
  setTheme: (next: Theme) => void;
}

/**
 * Reads/writes one surface's theme preference (first for the admin
 * portal, shared with the employee web chat — the admin's
 * `lib/useTheme.ts` binds it to its own store). `store` must be stable
 * across renders (a module constant or a memoised value).
 *
 * The surface's inline bootstrap script already applied the stored value to
 * `<html data-theme>` before this hook's component mounts (no flash); this
 * hook's job is (1) reflect that state into React for the switch UI, (2)
 * apply a NEW choice immediately (no reload), and (3) keep "system" live
 * against OS changes via a `matchMedia` listener while it's active.
 */
export function useThemePreference(store: ThemeStore): UseThemePreferenceResult {
  const [theme, setThemeState] = useState<Theme>(DEFAULT_THEME);
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>("dark");

  // Sync from localStorage on mount — the inline script already set the
  // attribute, so this brings React's own `theme` state in line with what's
  // on screen rather than re-deciding it. Deliberately does NOT also set
  // `resolvedTheme`: the effect below must be the ONLY place it is derived
  // from `theme`.
  useEffect(() => {
    setThemeState(store.getStoredTheme());
  }, [store]);

  // Resolves `theme` into `resolvedTheme` — including the first render's
  // default — AND, while "system" is active, keeps it live against OS
  // changes. CSS's own `@media (prefers-color-scheme)` block repaints the
  // tokens with no JS at all; `resolvedTheme` only feeds UI that needs to
  // know the effective theme.
  //
  // This MUST be one effect keyed on `theme`, not two (a mount-time seed
  // plus a listener): React runs every effect of one commit with THAT
  // render's closures, so a separately-keyed seed would resolve the stale
  // default on the first commit and flash the wrong resolvedTheme for one
  // render before correcting itself.
  useEffect(() => {
    setResolvedTheme(resolveTheme(theme));
    if (theme !== "system") return;
    const media = prefersLightMedia();
    if (!media) return;
    const onChange = () => setResolvedTheme(resolveTheme("system"));
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, [theme]);

  const setTheme = useCallback(
    (next: Theme) => {
      setThemeState(next);
      store.setStoredTheme(next);
      applyTheme(next);
      setResolvedTheme(resolveTheme(next));
    },
    [store]
  );

  return { theme, resolvedTheme, setTheme };
}
