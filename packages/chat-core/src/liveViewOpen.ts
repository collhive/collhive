/**
 * Opening a live view's stream, for the chat and for Try it alike.
 *
 * The backend itself waits for a stream the runner has not registered yet, so a retry here is
 * only for the gaps between those waits, and it is BOUNDED (`boundMs`: a short window in the
 * chat, a longer one for Try it, whose run may first start a container): a call that never
 * gets a channel, or ended before the open arrived, must not be asked about for ever. A 410
 * (the runner says the call is over) stops it at once.
 *
 * The announcement of a call reaches the browser before the runner has registered the call's
 * stream, so a 404 is often just "not there yet": retry (about once a second, the wait
 * abortable by the caller's signal) until the handle expires or the caller gives up (the call
 * or turn ended: it aborts). A 429 (all the viewers are taken) is retried only a couple of
 * times with a growing wait. Any other failure (a network error, another status) is final.
 */

/** Pause between tries after a 404. */
export const LIVE_VIEW_RETRY_MS = 1000;
/** After a 429: how many more tries, and the first wait (doubling). */
export const LIVE_VIEW_BUSY_RETRIES = 2;
export const LIVE_VIEW_BUSY_FIRST_MS = 2000;
const FALLBACK_WAIT_MS = 10 * 60 * 1000;

/**
 * When the handle expires (ms since the epoch), read from its signed payload (public data:
 * the backend still verifies the whole handle); null when it cannot be read.
 */
export function handleExpiresAt(handle: string): number | null {
  try {
    const payload = handle.split(".")[0];
    const base64 = payload.replace(/-/g, "+").replace(/_/g, "/");
    const json = JSON.parse(atob(base64 + "=".repeat((4 - (base64.length % 4)) % 4)));
    return typeof json.e === "number" ? json.e * 1000 : null;
  } catch {
    return null;
  }
}

/** Resolves after `ms`, or at once (without error) when the signal aborts. */
export function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done, { once: true });
  });
}

/** How long the chat keeps asking after the `tool_live` frame; Try it passes its own. */
export const LIVE_VIEW_CHAT_RETRY_BOUND_MS = 30_000;

export interface OpenRetryOptions {
  /** The most to keep asking after the first try (default: the chat's bound). */
  boundMs?: number;
  now?: () => number;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
}

export async function openLiveViewRetrying(
  open: (handle: string, signal: AbortSignal) => Promise<Response>,
  handle: string,
  signal: AbortSignal,
  {
    boundMs = LIVE_VIEW_CHAT_RETRY_BOUND_MS,
    now = Date.now,
    sleep = abortableSleep,
  }: OpenRetryOptions = {}
): Promise<Response> {
  const bound = now() + boundMs;
  const until = Math.min(handleExpiresAt(handle) ?? bound + FALLBACK_WAIT_MS, bound);
  let busy = 0;
  for (;;) {
    try {
      return await open(handle, signal);
    } catch (e) {
      const status = (e as { status?: number }).status;
      if (signal.aborted) throw e;
      let wait: number;
      if (status === 404) {
        wait = LIVE_VIEW_RETRY_MS;
      } else if (status === 429 && busy < LIVE_VIEW_BUSY_RETRIES) {
        wait = LIVE_VIEW_BUSY_FIRST_MS * 2 ** busy;
        busy += 1;
      } else {
        throw e;
      }
      if (now() + wait >= until) throw e;
      await sleep(wait, signal);
      if (signal.aborted) throw e;
    }
  }
}
