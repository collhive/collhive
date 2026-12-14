import type { Turn } from "./types";

/**
 * The engine's one "a turn of this client is in flight" rule: streaming,
 * or paused for an OAuth consent or a credential the employee is asked
 * for. Sending (and attaching) is held back while it holds
 * (`useChatEngine`'s `canSend`), though the composer textarea stays typable
 * so the next message can be drafted. A conversation re-read must never land over such a turn
 * (the "last seen alive" poll).
 */
export function isTurnInFlight(turn: Turn): boolean {
  return (
    turn.status === "pending" ||
    turn.status === "needs_consent" ||
    turn.status === "needs_credential"
  );
}

export function anyTurnInFlight(turns: Turn[]): boolean {
  return turns.some(isTurnInFlight);
}

/**
 * What holds sending back: a turn in flight, EXCEPT when
 * every one in flight is PAUSED on the server (`pausedFor`: the soft-limit
 * question or the desktop). A paused turn holds nothing and a new message
 * counts as Stop for it (the server ends it, then runs the message), so the
 * composer stays usable beside Stop.
 */
export function sendingBlocked(turns: Turn[]): boolean {
  const inFlight = turns.filter(isTurnInFlight);
  return inFlight.length > 0 && !inFlight.every((t) => t.status === "pending" && t.pausedFor);
}
