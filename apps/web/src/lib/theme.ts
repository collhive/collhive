/**
 * The employee web chat's theme preference: the shared
 * `@collhive/brand/theme` logic bound to the web chat's own localStorage key,
 * separate from the admin portal's `collhive_admin_theme` so the two never
 * share a choice when served from one origin. No stored choice = `system`
 * (decision 2026-10-08). Read by the root layout's bootstrap
 * script and, through the adapter's `getThemeStorageKey`, by the settings
 * menu's Theme group.
 */
import { createThemeStore } from "@collhive/brand/theme";

export const WEB_THEME_STORAGE_KEY = "collhive_web_theme";

export const webThemeStore = createThemeStore(WEB_THEME_STORAGE_KEY);
