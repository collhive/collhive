/**
 * The one hand-built date/time formatter for a trace row's own instant, plus the two small helpers every hand-built formatter shares
 * (`pad2`, `MONTH_ABBREVIATIONS`; chat-ui's `runFormatting.ts` imports them
 * from here). Hand-built, never `toLocale*String`, so day-month order and the
 * 24-hour clock stay the same across locales and environments.
 */

export const MONTH_ABBREVIATIONS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

export function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

/**
 * "12 Nov 2026, 14:07:32" — the viewer's local date and 24-hour time with
 * seconds (rows of one turn land seconds apart). Empty string for an absent or
 * unparseable instant, so callers render nothing rather than a placeholder.
 */
export function formatTraceTimestamp(ts: string | null | undefined): string {
  if (!ts) return "";
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return "";
  const date = `${d.getDate()} ${MONTH_ABBREVIATIONS[d.getMonth()]} ${d.getFullYear()}`;
  return `${date}, ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
