/** The words of the saved-draft feature, shared by every shell. */

/** The save button's accessible name. */
export const SAVE_DRAFT_LABEL = "Save as draft";
/** The pill's ×: discards the draft. */
export const DISCARD_DRAFT_LABEL = "Discard draft";
/** The polite live-region announcement after a successful save. */
export const DRAFT_SAVED_ANNOUNCEMENT = "Draft saved. Select the draft to continue editing.";
export const DRAFT_SAVE_FAILED = "Couldn't save the draft. Your text is still here.";
export const DRAFT_DISCARD_FAILED = "Couldn't discard the draft. Try again.";
/** The notice shown in the pill's place after a discard. */
export const DRAFT_DISCARDED_LABEL = "Draft discarded";
export const UNDO_DRAFT_LABEL = "Undo";
/** The Undo button's accessible name (it still contains the visible "Undo"). */
export const UNDO_DRAFT_ARIA_LABEL = "Undo discard draft";
/** Spoken when the notice appears (the notice itself is not a live region). */
export const DRAFT_DISCARDED_ANNOUNCEMENT = "Draft discarded. Undo is available.";
/** Spoken after a successful Undo. */
export const DRAFT_RESTORED_ANNOUNCEMENT = "Draft restored.";
export const DRAFT_UNDO_FAILED = "Couldn't restore the draft. Its text is back in the composer.";
/** How long the "Draft discarded · Undo" notice stays before it goes. */
export const DRAFT_UNDO_SECONDS = 8;
/** The pill shows the draft's first words. */
export const DRAFT_PILL_PREVIEW_CHARS = 40;

/**
 * The text as user-perceived characters (an emoji with its modifiers, a letter
 * with its accent stays whole) where `Intl.Segmenter` exists; code points
 * elsewhere (some mobile engines have no Segmenter).
 */
function graphemes(text: string): string[] {
  const Segmenter = (
    Intl as unknown as {
      Segmenter?: new (
        locale?: string,
        options?: { granularity: "grapheme" }
      ) => { segment(input: string): Iterable<{ segment: string }> };
    }
  ).Segmenter;
  if (!Segmenter) return Array.from(text);
  return Array.from(
    new Segmenter(undefined, { granularity: "grapheme" }).segment(text),
    (s) => s.segment
  );
}

/**
 * The pill's text: "Draft: " and the first ~40 characters (line breaks and
 * runs of spaces shown as one space), with "…" when the draft is longer.
 */
export function draftPillLabel(text: string): string {
  const flat = text.replace(/\s+/g, " ").trim();
  const chars = graphemes(flat);
  if (chars.length <= DRAFT_PILL_PREVIEW_CHARS) return `Draft: ${flat}`;
  return `Draft: ${chars.slice(0, DRAFT_PILL_PREVIEW_CHARS).join("").trimEnd()}…`;
}
