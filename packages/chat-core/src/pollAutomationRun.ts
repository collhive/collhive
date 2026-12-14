import type { CollHiveClient } from "@collhive/api-client";

export interface PollAutomationRunOptions {
  /** Milliseconds between polls. */
  intervalMs?: number;
  /** Give up after this many milliseconds and resolve `false`. */
  timeoutMs?: number;
  /**
   * Stop polling early — resolves `false` as soon as
   * the signal aborts, checked before each network call and before each
   * inter-poll sleep. Without this, a caller whose component unmounts
   * mid-poll (e.g. the user hits "← Back to chat" while "Run now" is
   * still waiting) keeps polling in the background and then calls
   * `setState`/`onRunSettled` against a dead screen once it resolves.
   */
  signal?: AbortSignal;
}

/**
 * Poll `GET /api/automations/{id}/runs` until a run that started AT OR
 * AFTER *startedAfter* reaches a terminal status (anything but
 * `"running"`), or the timeout elapses.
 *
 * Why this exists: `POST .../run`'s 202 Accepted only confirms the run
 * STARTED — the backend executes it in a detached background task, and
 * the `automation_run_deliveries` row (the deliveries list's data, which feeds the thread strip)
 * is written only once that background run reaches its own delivery step,
 * well after the 202 response. Refetching the deliveries list/Running immediately
 * on 202 (the pre- behaviour) races that write and routinely misses
 * the very row the refetch exists to surface. *startedAfter* (an ISO
 * timestamp captured by the caller BEFORE issuing the run) distinguishes
 * the NEW run from stale history — necessary because a fresh run's
 * `automation_runs` row can itself briefly read `status: "running"` before
 * this function's very first poll, and because an automation may have no
 * prior runs at all (no "known previous run id" to diff against).
 *
 * Returns `true` iff a new terminal run was actually observed — callers
 * (`AutomationsScreen`'s `onRunSettled`, `AutomationInstanceScreen`'s own
 * "Run now") should refetch Deliveries/Running ONLY on `true`; a `false`
 * (timeout, abort, or the run genuinely still in flight) means there is
 * nothing new to show yet and an immediate refetch would repeat the exact
 * race.
 */
export async function pollAutomationRunUntilTerminal(
  client: Pick<CollHiveClient, "listAutomationRuns">,
  automationId: string,
  startedAfter: string,
  { intervalMs = 1000, timeoutMs = 30000, signal }: PollAutomationRunOptions = {}
): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  const afterMs = new Date(startedAfter).getTime();

  while (Date.now() < deadline) {
    if (signal?.aborted) return false;
    let runs: Awaited<ReturnType<CollHiveClient["listAutomationRuns"]>>;
    try {
      runs = await client.listAutomationRuns(automationId, { limit: 1 });
    } catch {
      return false;
    }
    if (signal?.aborted) return false;
    const latest = runs[0];
    if (latest && new Date(latest.started_at).getTime() >= afterMs && latest.status !== "running") {
      return true;
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  return false;
}
