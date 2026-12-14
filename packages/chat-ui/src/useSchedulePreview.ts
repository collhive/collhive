import { ApiError } from "@collhive/api-client";
import type { SchedulePreviewRequest, SchedulePreviewResponse } from "@collhive/types";
import { useEffect, useState } from "react";

/** A preview that has not answered by then counts as failed (it does not block Save). */
export const SCHEDULE_PREVIEW_TIMEOUT_MS = 10_000;

/** The longest cron the backend accepts (`SchedulePreviewRequest.cron`). */
const MAX_CRON_LENGTH = 128;

/** How long the editor waits after the last keystroke before asking the backend. */
export const SCHEDULE_PREVIEW_DEBOUNCE_MS = 300;

export type SchedulePreviewFn = (body: SchedulePreviewRequest) => Promise<SchedulePreviewResponse>;

/** One upcoming occurrence; `windowEnd` is set only for a schedule with a spread. */
export interface SchedulePreviewWindow {
  start: string;
  windowEnd: string | null;
}

export interface SchedulePreviewState {
  /**
   * `idle`: nothing to preview (no cron); `pending`: the value changed and the
   * answer is not back; `valid` / `invalid`: the backend's verdict for the
   * CURRENT value; `failed`: the call itself failed (the server still
   * validates on save, so this does not block it).
   */
  status: "idle" | "pending" | "valid" | "invalid" | "failed";
  summary: string | null;
  nextRuns: string[];
  windows: SchedulePreviewWindow[];
  error: string | null;
}

const IDLE: SchedulePreviewState = {
  status: "idle",
  summary: null,
  nextRuns: [],
  windows: [],
  error: null,
};
const PENDING: SchedulePreviewState = {
  status: "pending",
  summary: null,
  nextRuns: [],
  windows: [],
  error: null,
};

/**
 * Debounced live preview of a cron + timezone. The backend is
 * the only thing that describes a schedule or computes its runs; this hook
 * only asks. A response for a value that has since changed is dropped.
 */
export function useSchedulePreview(
  preview: SchedulePreviewFn | undefined,
  cron: string,
  timezone: string,
  enabled: boolean,
  jitterSeconds: number | null = null
): SchedulePreviewState {
  const [answered, setAnswered] = useState<{ key: string; state: SchedulePreviewState }>({
    key: "",
    state: IDLE,
  });
  const active = enabled && !!preview && cron.trim() !== "";
  const key = active ? `${cron.trim()}\u0000${timezone || "UTC"}\u0000${jitterSeconds ?? ""}` : "";

  useEffect(() => {
    if (!active || !preview) return;
    let cancelled = false;
    let timeout: ReturnType<typeof setTimeout> | undefined;
    const timer = setTimeout(() => {
      const timedOut = new Promise<never>((_, reject) => {
        timeout = setTimeout(
          () => reject(new Error("schedule preview timed out")),
          SCHEDULE_PREVIEW_TIMEOUT_MS
        );
      });
      Promise.race([
        preview({
          cron: cron.trim(),
          timezone: timezone || "UTC",
          ...(jitterSeconds ? { jitter_seconds: jitterSeconds } : {}),
        }),
        timedOut,
      ]).then(
        (res) => {
          clearTimeout(timeout);
          if (cancelled) return;
          setAnswered({
            key,
            state: res.valid
              ? {
                  status: "valid",
                  summary: res.summary ?? null,
                  nextRuns: res.next_runs ?? [],
                  windows: (res.windows ?? []).map((w) => ({
                    start: w.start,
                    windowEnd: w.window_end ?? null,
                  })),
                  error: null,
                }
              : {
                  status: "invalid",
                  summary: null,
                  nextRuns: [],
                  windows: [],
                  error: res.error ?? "This schedule is not valid.",
                },
          });
        },
        (error) => {
          clearTimeout(timeout);
          if (cancelled) return;
          // The backend refusing the request itself (422: an over-long cron or
          // zone) is a verdict on the schedule, not a failure to check it.
          if (error instanceof ApiError && error.status === 422) {
            setAnswered({
              key,
              state: {
                status: "invalid",
                summary: null,
                nextRuns: [],
                windows: [],
                error:
                  cron.trim().length > MAX_CRON_LENGTH
                    ? `The cron expression is too long (at most ${MAX_CRON_LENGTH} characters).`
                    : "This schedule was not accepted.",
              },
            });
            return;
          }
          setAnswered({
            key,
            state: {
              status: "failed",
              summary: null,
              nextRuns: [],
              windows: [],
              error: "Could not check this schedule. It is checked again when you save.",
            },
          });
        }
      );
    }, SCHEDULE_PREVIEW_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
      clearTimeout(timeout);
    };
  }, [preview, active, key, cron, timezone, jitterSeconds]);

  if (!active) return IDLE;
  return answered.key === key ? answered.state : PENDING;
}
