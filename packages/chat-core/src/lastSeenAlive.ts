import { useEffect, useState } from "react";
import type { PlatformAdapter } from "./adapter";
import { formatDuration } from "./duration";
import type { LastSeenAlive } from "./types";

const SECOND_MS = 1000;

/**
 * The process running a turn sends a small
 * `turn_alive` frame with every heartbeat (30 s). A client following a turn it
 * did not start that has heard NOTHING for this long re-reads the conversation:
 * the process died, and the read ends the attempt (Continue / Retry). It
 * mirrors the backend's `CHAT_TURN_DEAD_AFTER_SECONDS` (2 beats + 15 s = 75 s)
 * plus a margin, so the server agrees the turn is dead when the client asks.
 */
export const TURN_SILENCE_REREAD_MS = 80_000;
/** How often the silence is checked. */
export const TURN_SILENCE_CHECK_MS = 5_000;

/**
 * The server's staleness bound, mirrored: the
 * backend's `CHAT_TURN_HEARTBEAT_STALE_SECONDS` (`backend/constants.py`,
 * 120 s), past which a heartbeat means the turn's process is gone. A
 * running line whose age ticks past it reads "stopped" at once, rather
 * than "still working … 2 min 25 s ago" until the next re-read (which
 * then brings ↻ Retry). Keep the two equal.
 */
export const HEARTBEAT_STALE_MS = 120_000;

/**
 * The bubble's line for a turn running elsewhere, one copy for web, desktop
 * and mobile.
 *
 * - `text`: what is shown; its age ticks ("last seen alive 21 s ago").
 * - `announce`: what assistive tech is told — the state only, so it changes
 *   (and is announced) once per change, never every second.
 * - `running`: the state shown — the server's, flipped to stopped once the
 *   ticking age passes `HEARTBEAT_STALE_MS`.
 */
export type LastSeenAliveNote = { text: string; announce: string; running: boolean };

export const STILL_WORKING_ELSEWHERE = "Still working on another device or tab";
export const ANSWER_STOPPED = "This answer stopped";

export function lastSeenAliveNote(alive: LastSeenAlive, ageMs: number): LastSeenAliveNote {
  const running = alive.running && ageMs < HEARTBEAT_STALE_MS;
  const announce = running ? STILL_WORKING_ELSEWHERE : ANSWER_STOPPED;
  return { text: `${announce} — last seen alive ${formatDuration(ageMs)} ago`, announce, running };
}

/**
 * The age of *alive* now: the server's age plus the time since it was read
 * (this client's clock measures only that interval). Re-renders the caller
 * once a second while *alive* is set.
 */
export function useLastSeenAge(alive: LastSeenAlive | undefined): number {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!alive) return;
    const timer = setInterval(() => setTick((n) => n + 1), SECOND_MS);
    return () => clearInterval(timer);
  }, [alive]);
  return alive ? alive.ageMs + Math.max(0, Date.now() - alive.readAt) : 0;
}

/**
 * Calls *cb* each time the app regains focus: the platform's own signal
 * (`PlatformAdapter.onAppFocus` — the mobile adapter's AppState), else the
 * browser window's `focus` (web, desktop). Returns the unsubscribe.
 */
export function subscribeAppFocus(adapter: PlatformAdapter, cb: () => void): () => void {
  if (adapter.onAppFocus) return adapter.onAppFocus(cb);
  if (typeof window === "undefined" || typeof window.addEventListener !== "function") {
    return () => {};
  }
  window.addEventListener("focus", cb);
  return () => window.removeEventListener("focus", cb);
}
