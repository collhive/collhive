/**
 * Durations in the employee's words — the one formatter the
 * retry countdown, the details-on recovery line and the Detailed view trace
 * lines share, on every surface (web, desktop, mobile). Pure: no React, no
 * DOM.
 */

const SECOND_MS = 1000;
const MINUTE_S = 60;
const HOUR_S = 3600;

/**
 * "45 s", "1 min 20 s", "1 h 2 min" — whole seconds, rounded UP so a
 * countdown never shows "0 s" while time is left (a 300 ms wait reads
 * "1 s"); hours only from one hour, and then no seconds. Zero, a negative
 * or a non-finite value reads "0 s".
 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0 s";
  const total = Math.ceil(ms / SECOND_MS);
  if (total < MINUTE_S) return `${total} s`;
  if (total < HOUR_S) {
    const minutes = Math.floor(total / MINUTE_S);
    const seconds = total % MINUTE_S;
    return seconds ? `${minutes} min ${seconds} s` : `${minutes} min`;
  }
  const hours = Math.floor(total / HOUR_S);
  const minutes = Math.floor((total % HOUR_S) / MINUTE_S);
  return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
}

const UNIT_MS: Record<string, number> = {
  ms: 1,
  s: SECOND_MS,
  m: MINUTE_S * SECOND_MS,
  h: HOUR_S * SECOND_MS,
};
const DURATION_HEADER = /^(?:\d+(?:\.\d+)?(?:ms|h|m|s))+$/;
const DURATION_PART = /(\d+(?:\.\d+)?)(ms|h|m|s)/g;

/**
 * A rate-limit reset header written as a duration — OpenAI's "12s",
 * "6m0s", "1.5s", "12ms" — in ms; `null` for anything else (a timestamp, a
 * bare number whose unit differs by provider), which is then shown as sent.
 */
export function parseDurationHeader(value: string): number | null {
  const v = value.trim();
  if (!DURATION_HEADER.test(v)) return null;
  let ms = 0;
  for (const [, amount, unit] of v.matchAll(DURATION_PART)) {
    ms += Number(amount) * UNIT_MS[unit];
  }
  return ms;
}
