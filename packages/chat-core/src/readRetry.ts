import { ApiError } from "@collhive/api-client";

/**
 * A conversation painted from the cache is re-read in the
 * background, and Send waits for that read. When the read fails it is tried
 * again by itself (nothing else in chat-core retries a read like this:
 * `pollAutomationRun` polls to a terminal state, not to a success).
 */

/** The wait before retry n (0-based): 1 s, 2 s, 4 s, then every 10 s. */
export function readRetryDelayMs(attempt: number): number {
  return [1000, 2000, 4000][attempt] ?? 10000;
}

/** How long failures must last before the hold's reason says so. */
export const READ_FAILING_NOTICE_MS = 3000;

/** Why Send is off while a cached conversation is being re-read. */
export const SEND_HELD_REASON = "Refreshing this conversation. You can send when it finishes.";

/** The same, once the re-read has been failing for a while. */
export const SEND_HELD_FAILING_REASON = "Can't refresh this conversation. Retrying…";

export function sendHeldReason(readFailing: boolean): string {
  return readFailing ? SEND_HELD_FAILING_REASON : SEND_HELD_REASON;
}

/** A read the server refused for good (gone or no longer allowed): retrying cannot help. */
export function isFinalReadFailure(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.status === 403);
}
