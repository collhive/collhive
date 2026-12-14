import type { UserChoiceOut, UserChoicePayload } from "@collhive/types";
import type { UserChoiceCard } from "./types";

/**
 * The `ask_user` tool's question, as the employee sees it. One copy
 * for web, desktop and mobile.
 *
 * The model asks the employee to choose before it goes on; the turn is PAUSED
 * and the bubble shows a card (`Turn.userChoicePrompt`): the
 * question, a radio group (or checkboxes when several may be picked), each
 * option's description under its label, an optional "Other" with a text field,
 * Submit and Skip. The reply goes back as a `user_choice_reply` frame and the
 * SAME run resumes. Once answered the card collapses to "You chose: …"
 * (`Turn.userChoices`), kept with the stored answer message across reloads.
 *
 * Everything the model wrote (the question and each option) is PLAIN TEXT: a
 * client renders it as text, never as markup or links.
 */

/** The text of the "Other" row. */
export const USER_CHOICE_OTHER_LABEL = "Other";
/** The placeholder of the "Other" text field. */
export const USER_CHOICE_OTHER_PLACEHOLDER = "Type your own answer";
export const USER_CHOICE_SUBMIT_LABEL = "Submit";
export const USER_CHOICE_SKIP_LABEL = "Skip";
/** The most characters the "Other" text field takes (the server refuses more). */
export const USER_CHOICE_OTHER_MAX_CHARS = 1000;
/** Said (politely, to a screen reader) when the card appears. */
export const USER_CHOICE_ANNOUNCEMENT = "The assistant is asking you to choose.";
/** Said on the card: the question and options are the assistant's own words. */
export const USER_CHOICE_FRAMING = "Question and options written by the assistant:";
/** Said on a collapsed card the employee did not answer. */
export const USER_CHOICE_SKIPPED_TEXT = "No answer, skipped";

/** What a collapsed card says: "You chose: A, B" or "No answer, skipped". */
export function userChoiceSummary(card: UserChoiceCard): string {
  if (card.outcome !== "answered") return USER_CHOICE_SKIPPED_TEXT;
  const parts = card.otherText ? [...card.answer, card.otherText] : card.answer;
  return `You chose: ${parts.join(", ")}`;
}

/** Whether a selection can be submitted: one choice in all for a single-choice
 *  question, at least one for a multiple one. */
export function canSubmitUserChoice(
  multiple: boolean,
  selected: readonly string[],
  otherSelected: boolean,
  otherText: string
): boolean {
  const other = otherSelected && otherText.trim().length > 0 ? 1 : 0;
  const count = selected.length + other;
  return multiple ? count >= 1 : count === 1;
}

/** A stored question (`MessageOut.user_choices`, `ResponseFrame.user_choices`) as a card. */
export function toUserChoiceCard(c: UserChoiceOut): UserChoiceCard {
  return {
    question: c.question,
    options: c.options.map((o) => ({ label: o.label, description: o.description ?? null })),
    multiple: c.multiple === true,
    allowOther: c.allow_other !== false,
    outcome: c.outcome,
    answer: c.answer ?? [],
    otherText: c.other_text ?? null,
  };
}

/**
 * The Detailed view line for a `user_choice` trace row (following the conventions): the
 * question the assistant asked and how it ended.
 */
export function describeUserChoice(payload: Partial<UserChoicePayload> | null | undefined): string {
  const asked = payload?.question ? `Asked you: ${payload.question}` : "Asked you to choose";
  if (payload?.outcome === "answered") {
    // What was typed under Other is never in the trace: only how long it was.
    const typed = payload.other_text_chars
      ? `typed their own answer (${payload.other_text_chars} chars)`
      : "";
    const labels =
      (payload.answer ?? []).length > 0 ? `you chose ${payload.answer?.join(", ")}` : "";
    return `${asked} — ${[labels, typed].filter(Boolean).join("; ")}`;
  }
  if (payload?.outcome === "expired") return `${asked} — no answer, skipped`;
  if (payload?.outcome === "skipped") return `${asked} — you skipped`;
  return asked;
}
