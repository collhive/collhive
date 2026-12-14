import type { CollHiveClient } from "@collhive/api-client";
import { ApiError } from "@collhive/api-client";
import { useCallback, useEffect, useRef, useState } from "react";
import { pollAutomationRunUntilTerminal } from "./pollAutomationRun";

/**
 * ↻ Retry and Continue of a FAILED automation run, one copy for
 * web, desktop and mobile. Both start a NEW run linked to the failed one; the
 * server decides what a run offers (`AutomationRunOut.can_retry` /
 * `can_continue`, `MessageOut.run_retry`) and the client only renders it.
 */
export type RunRedoKind = "retry" | "continue";

type RedoClient = Pick<
  CollHiveClient,
  "retryAutomationRun" | "continueAutomationRun" | "listAutomationRuns"
>;

/**
 * What ↻ Retry's confirm is given for a run: the writes it made, or `null` —
 * it wrote but the labels cannot be read — for the generic "may already have
 * run tools" question; `[]` (no confirm) when it wrote nothing.
 */
export function runWroteTools(
  wrote: boolean | undefined,
  tools: string[] | undefined
): string[] | null {
  if (tools && tools.length > 0) return tools;
  return wrote ? null : [];
}

/** The line shown when a Retry or Continue is refused or fails to start. */
export function runRedoErrorMessage(err: unknown, kind: RunRedoKind): string {
  if (err instanceof ApiError) {
    const detail = err.detail as unknown;
    if (typeof detail === "object" && detail !== null && "message" in detail) {
      const message = (detail as { message: unknown }).message;
      if (typeof message === "string" && message) return message;
    }
    if (err.status === 429) return "Too many runs are going at the moment — try again shortly.";
    if (typeof detail === "string" && detail) return detail;
  }
  return kind === "retry" ? "Could not retry this run." : "Could not continue this run.";
}

/**
 * Starts a Retry / Continue and waits for the new run to settle (a 202 only
 * confirms it started — the same wait Run now does), then calls
 * `onSettled` so the caller refetches its run list / Deliveries. `redoing`
 * is true from the click until then; `error` holds a refusal's message.
 * A `null` client (not signed in yet) does nothing.
 * Nothing is touched after unmount, and the wait stops.
 */
export function useRunRedo(client: RedoClient | null, onSettled?: () => void) {
  const [redoing, setRedoing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);
  const abort = useRef<AbortController | null>(null);
  const settledRef = useRef(onSettled);
  settledRef.current = onSettled;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      abort.current?.abort();
    };
  }, []);

  const redo = useCallback(
    async (automationId: string, runId: string, kind: RunRedoKind) => {
      if (!client) return;
      setRedoing(true);
      setError(null);
      const startedAfter = new Date().toISOString();
      const controller = new AbortController();
      abort.current = controller;
      try {
        if (kind === "retry") await client.retryAutomationRun(automationId, runId);
        else await client.continueAutomationRun(automationId, runId);
        const settled = await pollAutomationRunUntilTerminal(client, automationId, startedAfter, {
          signal: controller.signal,
        });
        if (mounted.current && settled) settledRef.current?.();
      } catch (e) {
        if (mounted.current) setError(runRedoErrorMessage(e, kind));
      } finally {
        if (mounted.current) setRedoing(false);
      }
    },
    [client]
  );

  return { redo, redoing, error, clearError: () => setError(null) };
}
