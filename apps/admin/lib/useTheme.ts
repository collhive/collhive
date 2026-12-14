import { type UseThemePreferenceResult, useThemePreference } from "@collhive/chat-ui";
import { adminThemeStore } from "./theme";

/**
 * Reads/writes the admin theme preference. The hook itself is
 * `@collhive/chat-ui`'s `useThemePreference` (shared with
 * the employee web chat); this binds it to the admin's own store
 * (`collhive_admin_theme`). See that hook for the behaviour.
 */
export function useTheme(): UseThemePreferenceResult {
  return useThemePreference(adminThemeStore);
}
