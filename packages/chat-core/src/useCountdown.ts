import { useEffect, useState } from "react";

const SECOND_MS = 1000;

/**
 * The time left until *deadline* (wall-clock ms), re-rendering
 * the caller as each whole second passes and stopping at 0. `undefined`
 * (no wait running) is 0 and starts no timer. The value is read from
 * `Date.now()` at render, so a re-render for any other reason is never
 * stale; the timer only schedules the next one, on the second boundary of
 * the time left (so a ceil-rounded "17 s" turns into "16 s" on time).
 */
export function useCountdown(deadline: number | undefined): number {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (deadline === undefined) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      const left = deadline - Date.now();
      if (left <= 0) return;
      timer = setTimeout(
        () => {
          setTick((n) => n + 1);
          schedule();
        },
        left % SECOND_MS || SECOND_MS
      );
    };
    schedule();
    return () => clearTimeout(timer);
  }, [deadline]);
  return deadline === undefined ? 0 : Math.max(0, deadline - Date.now());
}
