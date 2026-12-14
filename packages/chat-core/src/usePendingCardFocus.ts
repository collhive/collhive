import { type RefObject, useEffect, useRef } from "react";
import type { Turn } from "./types";

/** The request id of the card a pending turn is paused on, or undefined. */
export function pendingCardId(turn: Turn | undefined): string | undefined {
  if (!turn || turn.status !== "pending") return undefined;
  return (
    turn.userChoicePrompt?.requestId ??
    turn.toolConfirmPrompt?.requestId ??
    turn.toolLimitPrompt?.requestId
  );
}

export interface PendingCardFocusOptions {
  selectedId: string | null;
  turns: readonly Turn[];
  /**
   * The FRESH read of the open conversation (`selectedId`) has been APPLIED to `turns` (the
   * render that carries its turns) - not a cached paint, not the previous conversation's leftovers. Until it has, the conversation counts as
   * "just opened" and its card is focused whatever holds focus.
   */
  loaded: boolean;
  /** The id of a just-created conversation whose first turn is in flight (a live turn, not an open). */
  createdRef: RefObject<string | null>;
  /**
   * Bumped by every send the employee makes (`useChatEngine`'s `sendCount`). A send after the
   * conversation was opened, before its fresh read landed (a read that failed), ends the "just
   * opened" state: a later pause is then live. Only a send does: a turn merely in flight does not
   * (a paused or running turn on a conversation reopened from the cache is part of the open).
   */
  sendCount: number;
  /** A screen is shown over the thread: leave focus alone. */
  suspended: boolean;
  /**
   * Something already holds focus, so a live pause must not take it (the maintainer's decision
   * 2026-12-06): on web any control (composer, a sidebar row, Stop, Undo); on mobile a focused
   * text input, the only signal React Native gives.
   */
  focusIsTaken: () => boolean;
  /**
   * Bring the latest pending card into view and focus it. Returns false when the card is not
   * there to focus (nothing is then recorded as done, so a later render tries again).
   */
  focus: (cardId: string) => boolean | undefined;
}

/**
 * Decisions 2026-12-06 - shared by the web/desktop thread and the
 * mobile list: land the employee on a pending question card (a tool asking to be approved,
 * an `ask_user` question, the tool-call limit) the platform's own way.
 *
 * - Opening a conversation whose latest turn is paused on a card: always.
 * - A turn pausing while its conversation is already open: only when the employee is not
 *   typing - it never steals keystrokes.
 *
 * Once per card (its request id). The platform's `focus` decides what "focus" is.
 */
export function usePendingCardFocus({
  selectedId,
  turns,
  loaded,
  createdRef,
  suspended,
  sendCount,
  focusIsTaken,
  focus,
}: PendingCardFocusOptions) {
  // True from opening a conversation until its fresh read has been applied (or a card showed).
  const openingRef = useRef(false);
  // The turns array as it stood when the open conversation changed: the conversation being
  // LEFT's. The first render after a switch still carries it (the engine clears and hydrates
  // in effects), so nothing is done until `turns` is a different array, which is the new
  // conversation's own.
  const staleTurnsRef = useRef<readonly Turn[] | null>(null);
  const lastSelectedRef = useRef<string | null>(selectedId);
  const doneRef = useRef<string | null>(null);
  // `sendCount` when the conversation was opened: a different value later means the employee sent.
  const sendCountAtOpenRef = useRef(sendCount);

  if (lastSelectedRef.current !== selectedId) {
    lastSelectedRef.current = selectedId;
    const justCreated = selectedId !== null && createdRef.current === selectedId;
    openingRef.current = selectedId !== null && !justCreated;
    staleTurnsRef.current = justCreated ? null : turns;
    doneRef.current = null;
    sendCountAtOpenRef.current = sendCount;
  }

  const cardId = pendingCardId(turns[turns.length - 1]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: refs and callbacks are read fresh; the turns, the load state and the open conversation drive this
  useEffect(() => {
    if (suspended) return;
    if (turns === staleTurnsRef.current) return;
    if (sendCount !== sendCountAtOpenRef.current) openingRef.current = false;
    const opening = openingRef.current;
    if (cardId === undefined) {
      // The fresh read has been applied and these turns show no card: this was not an
      // open onto a card, so a later card is a live pause.
      if (opening && loaded) openingRef.current = false;
      return;
    }
    const key = `${selectedId}:${cardId}`;
    if (doneRef.current === key) return;
    if (!opening && focusIsTaken()) return;
    if (focus(cardId) === false) return;
    openingRef.current = false;
    doneRef.current = key;
  }, [selectedId, turns, cardId, loaded, suspended, sendCount]);
}
