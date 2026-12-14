/**
 * Admin-portal theme preference. The logic lives in
 * `@collhive/brand/theme`, shared with the employee web
 * chat; this module only binds it to the admin's own storage key, so the
 * admin's behaviour (key, default `system`, bootstrap script byte for byte)
 * is unchanged. See that module for the contract and UX.md §Brand Identity
 * for the human-readable spec.
 */
import { createThemeStore } from "@collhive/brand/theme";

export type { Theme } from "@collhive/brand/theme";
export {
  applyTheme,
  DEFAULT_THEME,
  isTheme,
  prefersLightMedia,
  resolveTheme,
  THEMES,
} from "@collhive/brand/theme";

/** Single source of truth for the admin's localStorage key — read by the
 * inline bootstrap script (as a literal string, see `themeInitScript`) AND
 * by `useTheme`, so the two can never drift onto different keys. */
export const THEME_STORAGE_KEY = "collhive_admin_theme";

export const adminThemeStore = createThemeStore(THEME_STORAGE_KEY);

export const getStoredTheme = adminThemeStore.getStoredTheme;

export const setStoredTheme = adminThemeStore.setStoredTheme;

/**
 * Source for the inline bootstrap `<script>` rendered in the root layout,
 * BEFORE first paint, so a reload opens directly in the saved theme with no
 * flash. Kept in sync with THEME_STORAGE_KEY/THEMES by the `themeInitScript`
 * describe block in `theme.test.ts`.
 */
export const themeInitScript = adminThemeStore.initScript;
