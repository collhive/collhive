"use client";

import type { EnvironmentSessionSummary } from "@collhive/types";
import { SANDBOX_POLL_INTERVAL_MS, SANDBOXES_GONE_MESSAGE } from "@/lib/runningSandboxes";
import { usePolledRead } from "./usePolledRead";

// An earlier backend reads `/sessions` as an environment id and answers 422
// (not a UUID); a missing route is a 404. Both mean "not on this server".
function isUnavailable(e: unknown): boolean {
  const status = e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
  return status === 404 || status === 422;
}

/**
 * Keeps the running-sandboxes list fresh: `usePolledRead`
 * (one read at a time, backoff on errors, a 404 or 422 stops it as `gone`:
 * the route is missing, or an older backend read `/sessions` as an
 * environment id).
 */
export function useSandboxPolling(
  fetchSessions: () => Promise<EnvironmentSessionSummary[]>,
  intervalMs: number = SANDBOX_POLL_INTERVAL_MS
): {
  sessions: EnvironmentSessionSummary[];
  loading: boolean;
  /** True once a read has succeeded: only then is an empty list "no sandboxes". */
  loaded: boolean;
  error: string | null;
  gone: boolean;
  refresh: () => void;
} {
  const { data, loading, loaded, error, gone, refresh } = usePolledRead(fetchSessions, {
    intervalMs,
    isUnavailable,
    unavailableMessage: SANDBOXES_GONE_MESSAGE,
    errorFallback: "Failed to load the running sandboxes",
  });
  return { sessions: data ?? [], loading, loaded, error, gone, refresh };
}
