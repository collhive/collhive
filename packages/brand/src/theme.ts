/**
 * Theme preference — the framework-free half, shared by every surface that
 * offers a System / Dark / Light switch (first the admin portal; it lives
 * here so the employee web chat reuses it, and
 * desktop can too). Per-browser, NOT tenant config — deliberately
 * unrelated to `GET /api/tenant/config`. See UX.md §Brand Identity for the
 * human-readable contract.
 *
 * It lives in `@collhive/brand` because this package already owns the other
 * half of the contract: `tokens.css`'s light rules match only the literal
 * `data-theme` values written here. Each surface binds its own storage key
 * with `createThemeStore(key)` (`collhive_admin_theme`, `collhive_web_theme`),
 * so two apps served from one origin never share a preference.
 *
 * The stored value is one of THEMES below and is written verbatim to
 * `<html data-theme="...">` — including the literal "system" value (rather
 * than leaving the attribute absent) so the DOM state is always
 * unambiguous and directly assertable (e.g. by a Playwright spec). CSS
 * (`tokens.css`) requires the LITERAL "system" value on `data-theme`, never
 * "absent" (an "absent OR
 * system" selector would let the light-preference media block fire on every
 * consumer whose root never sets the attribute). This is also exactly why
 * the init script's `catch` (below) sets the attribute to "system"
 * explicitly rather than leaving it unset: a storage-denied browser that
 * never sets `data-theme` at all would otherwise never match that media
 * block regardless of its OS preference. An explicit "dark"/"light" still
 * always wins over the OS preference either way.
 */

export type Theme = "system" | "dark" | "light";

export type ResolvedTheme = "dark" | "light";

export const THEMES: readonly Theme[] = ["system", "dark", "light"];

/** No stored choice = follow the OS (decision 2026-10-08, the
 * same default the admin portal has had). */
export const DEFAULT_THEME: Theme = "system";

/** The switch's options, in the order every surface renders them. Icons are
 * the host's concern (lucide's Monitor / Moon / Sun on the web surfaces). */
export const THEME_OPTIONS: ReadonlyArray<{ value: Theme; label: string }> = [
  { value: "system", label: "System" },
  { value: "dark", label: "Dark" },
  { value: "light", label: "Light" },
];

export function isTheme(value: unknown): value is Theme {
  return value === "system" || value === "dark" || value === "light";
}

/** Writes `theme` onto `<html data-theme>` immediately (no reload needed). */
export function applyTheme(theme: Theme): void {
  if (typeof document === "undefined") return;
  document.documentElement.setAttribute("data-theme", theme);
}

export function prefersLightMedia(): MediaQueryList | null {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return null;
  return window.matchMedia("(prefers-color-scheme: light)");
}

/** The theme actually rendered right now — resolves "system" against the
 * live OS preference; "dark"/"light" pass through unchanged. */
export function resolveTheme(theme: Theme): ResolvedTheme {
  if (theme !== "system") return theme;
  return prefersLightMedia()?.matches ? "light" : "dark";
}

/**
 * Source for the inline bootstrap `<script>` a surface renders BEFORE first
 * paint, so a reload opens directly in the saved theme with no flash.
 * Deliberately a plain string (not a function `.toString()`'d) so its
 * literals (the storage key, the three valid values) don't depend on this
 * module's bundling/minification — the script runs before any bundle does.
 *
 * The `catch` sets `data-theme="system"` explicitly rather
 * than leaving the attribute unset: `localStorage` can throw (private-mode
 * Safari, storage disabled by policy), and tokens.css's OS-light media
 * block only ever matches the LITERAL `data-theme="system"` value.
 *
 * Byte-identical, for the admin's key, to the string `apps/admin` shipped
 * before it moved here.
 */
export function buildThemeInitScript(storageKey: string): string {
  const fallback = JSON.stringify(DEFAULT_THEME);
  return `(function(){try{var k=${JSON.stringify(
    storageKey
  )};var v=localStorage.getItem(k);if(v!=="dark"&&v!=="light"&&v!=="system"){v=${fallback}}document.documentElement.setAttribute("data-theme",v)}catch(e){document.documentElement.setAttribute("data-theme",${fallback})}})();`;
}

/** One surface's theme preference, bound to its own localStorage key. */
export interface ThemeStore {
  /** The single source of truth for the key — read by `initScript` (as a
   * literal) AND by `getStoredTheme`/`setStoredTheme`, so the bootstrap
   * script and the switch can never drift onto different keys. */
  readonly storageKey: string;
  /** SSR-safe: returns DEFAULT_THEME when `localStorage` isn't available,
   * throws, or holds anything other than one of THEMES. */
  getStoredTheme(): Theme;
  /** Best-effort persistence — a storage failure is swallowed. */
  setStoredTheme(theme: Theme): void;
  /** `buildThemeInitScript(storageKey)`. */
  readonly initScript: string;
}

export function createThemeStore(storageKey: string): ThemeStore {
  return {
    storageKey,
    getStoredTheme() {
      if (typeof window === "undefined") return DEFAULT_THEME;
      try {
        const stored = window.localStorage.getItem(storageKey);
        return isTheme(stored) ? stored : DEFAULT_THEME;
      } catch {
        // Storage can throw (private-mode Safari, disabled storage) — fall
        // back rather than crash the whole shell over a preference read.
        return DEFAULT_THEME;
      }
    },
    setStoredTheme(theme) {
      if (typeof window === "undefined") return;
      try {
        window.localStorage.setItem(storageKey, theme);
      } catch {
        // Best-effort persistence — see getStoredTheme.
      }
    },
    initScript: buildThemeInitScript(storageKey),
  };
}
