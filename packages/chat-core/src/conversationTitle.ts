/** Longest conversation title the server accepts. Mirrors
 * `MAX_CONVERSATION_TITLE_LENGTH` in `backend/constants.py`, which the
 * schema publishes as `ConversationPatch.title.maxLength`; the test next to
 * this file fails if the two drift. */
export const CONVERSATION_TITLE_MAX_LENGTH = 200;

/** What a rename field's text becomes on save: trimmed, or `null` when
 * nothing is left (Save stays disabled). */
export function normalizeConversationTitle(raw: string): string | null {
  const trimmed = raw.trim();
  return trimmed === "" ? null : trimmed.slice(0, CONVERSATION_TITLE_MAX_LENGTH);
}
