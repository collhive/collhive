/**
 * The reveal box under an answer: a secret a tool minted for the employee
 * (a new webhook automation's trigger and signing secrets) that the model never saw. One copy
 * of the strings for web, desktop and mobile. The server decides what is held
 * (`ResponseFrame.secrets` / `MessageOut.secrets`, ids and labels only - a value is fetched on
 * Reveal from an owner-only route), the client never derives it.
 */

/** What stands in for the value until it is revealed (never the real length). */
export const SECRET_MASK = "••••••••••••";

export const SECRET_REVEAL_LABEL = "Reveal";
export const SECRET_HIDE_LABEL = "Hide";
export const SECRET_COPY_LABEL = "Copy";
export const SECRET_COPIED_LABEL = "Copied";
export const SECRET_DISMISS_LABEL = "Dismiss";
export const SECRET_DISMISS_CONFIRM_LABEL = "Dismiss secret";
export const SECRET_DISMISS_CANCEL_LABEL = "Keep";

/** The question Dismiss asks before it drops the secret. */
export const SECRET_DISMISS_CONFIRM_TEXT =
  "You won't be able to see this secret again. Rotate it on the Automations screen if you lose it.";

/** Under the items. */
export const SECRET_FOOTNOTE = "Shown once. Disappears in 24 h.";

/** After a dismiss or the 24 hours (also what a reload of such an answer reads). */
export const SECRET_UNAVAILABLE_TEXT =
  "Secret no longer available — rotate it on the Automations screen.";

/** Reveal or Copy could not get the value (expired, or the connection failed). */
export const SECRET_LOAD_FAILED_TEXT =
  "The secret could not be loaded. It may have expired — rotate it on the Automations screen.";

/** Said by the screen reader after Copy. The value is never spoken. */
export const SECRET_COPIED_ANNOUNCEMENT = "Secret copied to the clipboard.";

/** Said when the value appears: the one place it is deliberately made available to read. */
export const SECRET_REVEALED_ANNOUNCEMENT = "Secret revealed.";

export const SECRET_DISMISSED_ANNOUNCEMENT = "Secret dismissed.";

/**
 * The screen-reader name of an item's masked value. It never contains the value, and it
 * does not say how long it is.
 */
export function secretMaskedAccessibilityLabel(label: string): string {
  return `${label}: hidden. Use Reveal to show it.`;
}
