"use client";

import { useEffect, useRef, useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import {
  ENVIRONMENT_JOB_POLL_INTERVAL_MS,
  ENVIRONMENT_JOB_POLL_MAX_MS,
  isJobActive,
  JOB_GONE_MESSAGE,
  type JobStatus,
  jobPollDelay,
} from "@/lib/environmentJobs";

interface Job {
  id: string;
  status: JobStatus;
}

/** Something that happened to one job's polling; ignored once the job is replaced. */
interface Keyed<T> {
  jobId: string;
  value: T;
}

function isNotFound(e: unknown): boolean {
  return Boolean(e && typeof e === "object" && (e as { status?: unknown }).status === 404);
}

/**
 * Re-reads *job* while it is queued or running, handing each read to
 * `onJob`.
 *
 * - Every `ENVIRONMENT_JOB_POLL_INTERVAL_MS`; after consecutive failed
 *   reads the wait doubles, up to `ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS`
 *   (`jobPollDelay`), and the next good read restores the interval and
 *   clears `error`.
 * - A 404 stops at once (`gone`, with `JOB_GONE_MESSAGE`): the environment
 *   or the job was deleted, and asking again will not bring it back.
 * - It stops when the job leaves queued/running (the caller's state
 *   changes, and the effect's cleanup ends the loop), on unmount, when the
 *   job is replaced, and once `ENVIRONMENT_JOB_POLL_MAX_MS` of waiting has
 *   passed (`stopped`; `resume()` starts a fresh round for the same job).
 * - One read is in flight at a time. `error`, `stopped` and `gone` belong
 *   to the job they happened to: a new job starts clean.
 */
export function useJobPolling<J extends Job>(
  job: J | null,
  fetchJob: (id: string) => Promise<J>,
  onJob: (job: J) => void,
  errorPrefix: string
): { stopped: boolean; gone: boolean; error: string | null; resume: () => void } {
  // The latest callbacks, without restarting the loop when their identity changes.
  const fetchRef = useRef(fetchJob);
  const onJobRef = useRef(onJob);
  fetchRef.current = fetchJob;
  onJobRef.current = onJob;

  const [stoppedFor, setStoppedFor] = useState<string | null>(null);
  const [goneFor, setGoneFor] = useState<string | null>(null);
  const [error, setError] = useState<Keyed<string> | null>(null);

  const jobId = job?.id ?? null;
  const active = job !== null && isJobActive(job.status);
  const stopped = jobId !== null && stoppedFor === jobId;
  const gone = jobId !== null && goneFor === jobId;

  useEffect(() => {
    if (jobId === null || !active || stopped || gone) return;
    let cancelled = false;
    let waited = 0;
    let failures = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const schedule = (delay: number) => {
      if (waited + delay > ENVIRONMENT_JOB_POLL_MAX_MS) {
        setStoppedFor(jobId);
        return;
      }
      waited += delay;
      timer = setTimeout(tick, delay);
    };

    const tick = async () => {
      try {
        const next = await fetchRef.current(jobId);
        if (cancelled) return;
        failures = 0;
        setError(null);
        onJobRef.current(next);
      } catch (e) {
        if (cancelled) return;
        if (isNotFound(e)) {
          setError({ jobId, value: JOB_GONE_MESSAGE });
          setGoneFor(jobId);
          return;
        }
        failures += 1;
        setError({ jobId, value: `${errorPrefix}: ${apiErrorText(e, "the request failed")}` });
      }
      schedule(jobPollDelay(failures));
    };

    schedule(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [jobId, active, stopped, gone, errorPrefix]);

  return {
    stopped,
    gone,
    error: active && error !== null && error.jobId === jobId ? error.value : null,
    resume: () => setStoppedFor(null),
  };
}
