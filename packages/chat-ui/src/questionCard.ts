/** Marks a pending question card's container (tool approval, `ask_user`, tool-call limit). */
export const QUESTION_CARD_ATTR = "data-question-card";

/** Focus is on a control (composer, sidebar row, Stop, Undo, ...): only body or null means "nowhere". */
export function focusIsOnAControl(): boolean {
  const active = document.activeElement;
  return active !== null && active !== document.body;
}

/** The latest question card inside `root`, or undefined. */
export function latestQuestionCard(root: HTMLElement | null): HTMLElement | undefined {
  const cards = root?.querySelectorAll<HTMLElement>(`[${QUESTION_CARD_ATTR}]`);
  return cards?.[cards.length - 1];
}
