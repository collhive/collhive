"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import { SANDBOX_POLL_INTERVAL_MS, sandboxPollDelay } from "@/lib/runningSandboxes";

/**
 * Keeps one admin read fresh (generalised for the sandbox
 * View page and "Recently ended"), with the discipline of
 * `useJobPolling`:
 *
 * - **One read in flight.** The next read is scheduled when the previous one
 *   has finished (never on a fixed interval), so a slow server cannot pile
 *   reads up. `refresh()` while a read is in flight does not start a second
 *   one: it asks for exactly one more read straight after, so a change's
 *   result is never hidden behind a read that began before it.
 * - **Backoff on errors.** After consecutive failed reads the wait doubles
 *   (`sandboxPollDelay`, up to 60 s); the next good read restores the
 *   interval and clears `error`. The last good data stays on screen.
 * - **`isUnavailable` stops it** (`gone`): the route is missing or the item is
 *   not found; asking again will not bring it back. `unavailableMessage` (a
 *   string, or a function of the error) is then the `error`.
 * - **`isFinished(data)`** (optional) ends the polling after a read whose data
 *   says nothing more will change (the View page of an ended sandbox once its
 *   activity window has passed). That read is the last one; `refresh()` still
 *   reads on demand.
 * - **`pauseWhenHidden`** (optional, off by default, so the list page keeps
 *   its behaviour) skips the scheduled read while `document.hidden` and reads
 *   at once when the tab is visible again.
 * - It stops on unmount.
 */
export function usePolledRead<T>(
  fetcher: () => Promise<T>,
  options: {
    intervalMs?: number;
    isUnavailable: (e: unknown) => boolean;
    unavailableMessage: string | ((e: unknown) => string);
    errorFallback: string;
    isFinished?: (data: T) => boolean;
    pauseWhenHidden?: boolean;
  }
): {
  data: T | null;
  loading: boolean;
  /** True once a read has succeeded. */
  loaded: boolean;
  error: string | null;
  gone: boolean;
  refresh: () => void;
} {
  const { intervalMs = SANDBOX_POLL_INTERVAL_MS } = options;
  const fetchRef = useRef(fetcher);
  fetchRef.current = fetcher;
  const optionsRef = useRef(options);
  optionsRef.current = options;

  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [gone, setGone] = useState(false);

  const alive = useRef(true);
  const inFlight = useRef(false);
  const again = useRef(false);
  const failures = useRef(0);
  const stopped = useRef(false);
  const finished = useRef(false);
  const waitingForVisible = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const readRef = useRef<() => Promise<void>>(async () => {});

  readRef.current = async () => {
    if (inFlight.current) {
      again.current = true;
      return;
    }
    inFlight.current = true;
    waitingForVisible.current = false;
    clearTimeout(timer.current);
    try {
      const next = await fetchRef.current();
      if (!alive.current) return;
      failures.current = 0;
      finished.current = optionsRef.current.isFinished?.(next) ?? false;
      setData(next);
      setLoaded(true);
      setError(null);
    } catch (e) {
      if (!alive.current) return;
      if (optionsRef.current.isUnavailable(e)) {
        stopped.current = true;
        setGone(true);
        const message = optionsRef.current.unavailableMessage;
        setError(typeof message === "function" ? message(e) : message);
      } else {
        failures.current += 1;
        setError(apiErrorText(e, optionsRef.current.errorFallback));
      }
    } finally {
      inFlight.current = false;
      if (alive.current) {
        setLoading(false);
        if (!stopped.current) {
          if (again.current) {
            again.current = false;
            void readRef.current();
          } else if (finished.current) {
            // The last scheduled read has happened.
          } else {
            const delay =
              failures.current === 0
                ? intervalMs
                : Math.max(intervalMs, sandboxPollDelay(failures.current));
            timer.current = setTimeout(() => {
              if (optionsRef.current.pauseWhenHidden && document.hidden) {
                waitingForVisible.current = true;
                return;
              }
              void readRef.current();
            }, delay);
          }
        }
      }
    }
  };

  useEffect(() => {
    alive.current = true;
    stopped.current = false;
    void readRef.current();
    return () => {
      alive.current = false;
      clearTimeout(timer.current);
    };
  }, []);

  useEffect(() => {
    const onVisible = () => {
      if (!document.hidden && waitingForVisible.current && !stopped.current) {
        waitingForVisible.current = false;
        void readRef.current();
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  const refresh = useCallback(() => {
    if (!stopped.current) void readRef.current();
  }, []);

  return { data, loading, loaded, error, gone, refresh };
}
