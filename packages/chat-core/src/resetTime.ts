/**
 * A rate-limit reset in the viewer's words — the one formatter
 * the Detailed view trace line and the details-on recovery line share, on
 * every surface (web, desktop, mobile). Pure: no React, no DOM.
 *
 * - Under an hour away: relative — "in 12 min" (or "in 45 s" under a minute).
 * - An hour or more away: the viewer's local clock — "at 00:00 (15 Oct)",
 *   "at 17:30 today" when it is still today; the year is added only when it
 *   is not this one ("at 00:00 (15 Jan 2027)").
 * - Already past: the same local clock, in the past tense ("reset at …").
 * - Unreadable: the raw header value, as sent.
 *
 * The backend parses each reset header once and sends the moment as
 * `rate_limit.reset_at` (ISO 8601, UTC); this reads that first. A row
 * written before it carries only the raw value, so every absolute form a
 * provider sends is read here too: epoch milliseconds (>= 1e12), epoch
 * seconds (>= 1e9), RFC 3339 / ISO 8601, an HTTP date, and a Go / OpenAI
 * duration ("12s", "6m0s"), which counts from now. A plain number below
 * 1e9 is seconds from a moment we cannot know, so it stays raw. A value
 * that is not a date, or lies more than 366 days away (the backend's bound),
 * stays raw too — and when the row has the backend's `reset_at` map, a
 * header missing from it was rejected there: it is never re-parsed here.
 */
import { formatDuration, parseDurationHeader } from "./duration";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const MINUTE_MS = 60_000;
const HOUR_MS = 3_600_000;
const EPOCH_MS_MIN = 1e12;
const EPOCH_S_MIN = 1e9;
// The backend's bound (LLM_RATE_LIMIT_RESET_MAX_SECONDS): a reset further
// away than this is garbage — an epoch in microseconds, an overflow.
const MAX_AHEAD_MS = 366 * 24 * HOUR_MS;

const PLAIN_NUMBER = /^\d+(?:\.\d+)?$/;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/;
const HAS_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i;
const HTTP_DATE = /^[A-Za-z]{3}, \d{1,2} [A-Za-z]{3} \d{4}/;

/** The moment a raw reset value names on its own, else `null`. */
function absoluteMoment(raw: string): Date | null {
  const v = raw.trim();
  let ms: number;
  if (PLAIN_NUMBER.test(v)) {
    const n = Number(v);
    if (n >= EPOCH_MS_MIN) ms = n;
    else if (n >= EPOCH_S_MIN) ms = n * 1000;
    else return null;
  } else if (ISO_DATE.test(v)) {
    // No zone means UTC (the backend's reading), not the viewer's.
    ms = Date.parse(HAS_ZONE.test(v) ? v : `${v.replace(" ", "T")}Z`);
  } else if (HTTP_DATE.test(v)) {
    ms = Date.parse(v);
  } else {
    return null;
  }
  if (!Number.isFinite(ms)) return null;
  const date = new Date(ms);
  return Number.isNaN(date.getTime()) ? null : date;
}

function validDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return null;
  const date = new Date(ms);
  return Number.isNaN(date.getTime()) ? null : date;
}

const pad = (n: number) => String(n).padStart(2, "0");

function relative(diffMs: number): string {
  if (diffMs < MINUTE_MS) return `in ${formatDuration(diffMs)}`;
  // Nearest minute: "in 1 min" for 60.5 s, not "in 2 min".
  const minutes = Math.round(diffMs / MINUTE_MS);
  return minutes >= 60 ? "in 1 h" : `in ${minutes} min`;
}

function clock(moment: Date, now: Date): string {
  const time = `${pad(moment.getHours())}:${pad(moment.getMinutes())}`;
  const sameDay =
    moment.getFullYear() === now.getFullYear() &&
    moment.getMonth() === now.getMonth() &&
    moment.getDate() === now.getDate();
  if (sameDay) return `at ${time} today`;
  const year = moment.getFullYear() === now.getFullYear() ? "" : ` ${moment.getFullYear()}`;
  return `at ${time} (${moment.getDate()} ${MONTHS[moment.getMonth()]}${year})`;
}

export type ResetWhen = {
  /** "in 12 min", "at 00:00 (15 Oct)", or the raw value. */
  text: string;
  /** The moment has passed: the line says "reset", not "resets". */
  past: boolean;
};

/**
 * When a rate limit resets: *value* is the raw header, *resetAt* the
 * backend's parsed moment (preferred), *now* the clock (a seam for tests).
 */
export function formatResetWhen(
  value: string,
  resetAt?: string | null,
  now: Date = new Date(),
  parsedByBackend = false
): ResetWhen {
  // A new row: the backend parsed every header it could. No entry means it
  // rejected the value — show the raw text, never a guess of ours.
  if (parsedByBackend && !validDate(resetAt)) return { text: value, past: false };
  let moment = validDate(resetAt);
  if (!moment && !parsedByBackend) {
    moment = absoluteMoment(value);
    if (moment && moment.getTime() - now.getTime() > MAX_AHEAD_MS) moment = null;
  }
  if (moment) {
    const diff = moment.getTime() - now.getTime();
    if (diff > 0 && diff < HOUR_MS) return { text: relative(diff), past: false };
    return { text: clock(moment, now), past: diff <= 0 };
  }
  const ms = parseDurationHeader(value);
  if (ms !== null) return { text: `in ${formatDuration(ms)}`, past: false };
  return { text: value, past: false };
}
