/** Longest automation name the server accepts. Mirrors
 * `AutomationUpdate.display_name`'s `max_length`, which the schema publishes as
 * `maxLength`; the test next to this file fails if the two drift. */
export const AUTOMATION_NAME_MAX_LENGTH = 255;

/** What a rename field's text becomes on save: trimmed, or `null` when nothing
 * is left (Save stays disabled). Same convention as a conversation title. */
export function normalizeAutomationName(raw: string): string | null {
  const trimmed = raw.trim();
  return trimmed === "" ? null : trimmed.slice(0, AUTOMATION_NAME_MAX_LENGTH);
}
