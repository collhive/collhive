/**
 * Display helpers for the schedule editor: the viewer's
 * zone, the timezone list, and formatting of the backend's next-run instants.
 * Nothing here works out WHEN a schedule fires - the backend preview does.
 */

/** Shown only when `Intl.supportedValuesOf` is unavailable (older engines). */
export const FALLBACK_TIME_ZONES = [
  "UTC",
  "America/New_York",
  "America/Chicago",
  "America/Denver",
  "America/Los_Angeles",
  "America/Sao_Paulo",
  "Europe/London",
  "Europe/Paris",
  "Europe/Berlin",
  "Europe/Rome",
  "Europe/Madrid",
  "Africa/Cairo",
  "Asia/Dubai",
  "Asia/Kolkata",
  "Asia/Singapore",
  "Asia/Tokyo",
  "Australia/Sydney",
  "Pacific/Auckland",
];

/** The browser's own zone; "UTC" when it cannot be read. */
export function viewerTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

/** The searchable zone list: every IANA zone the engine knows, plus UTC and `extra` (a saved zone it does not list). */
export function listTimeZones(extra: string[] = []): string[] {
  let zones: string[] = [];
  try {
    const supported = (
      Intl as unknown as { supportedValuesOf?: (key: string) => string[] }
    ).supportedValuesOf?.("timeZone");
    if (supported && supported.length > 0) zones = supported;
  } catch {
    // fall through to the fallback list
  }
  if (zones.length === 0) zones = FALLBACK_TIME_ZONES;
  return [...new Set(["UTC", ...extra.filter(Boolean), ...zones])];
}

function formatIn(iso: string, timeZone: string | undefined, withZoneName: boolean): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    ...(withZoneName ? { timeZoneName: "short" } : {}),
    ...(timeZone ? { timeZone } : {}),
  }).format(date);
}

/** The UTC offset of `zone` at `date`, e.g. "GMT+01:00"; null where the engine cannot say. */
function offsetOf(date: Date, zone: string): string | null {
  try {
    return (
      new Intl.DateTimeFormat("en-US", { timeZone: zone, timeZoneName: "longOffset" })
        .formatToParts(date)
        .find((part) => part.type === "timeZoneName")?.value ?? null
    );
  } catch {
    return null;
  }
}

/**
 * ", at a random time up to 2 h after" for a schedule with a spread, else "": the
 * suffix of any text that falls back to the raw cron, so it never reads as one
 * fixed time.
 */
export function spreadSuffix(jitterSeconds: unknown): string {
  const seconds = Number(jitterSeconds);
  if (!Number.isInteger(seconds) || seconds <= 0) return "";
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const text = [hours ? `${hours} h` : "", minutes || !hours ? `${minutes} min` : ""]
    .filter(Boolean)
    .join(" ");
  return `, at a random time up to ${text} after`;
}

/** "every 1 hour", "every 15 minutes": the largest whole unit of an interval in seconds. */
export function describeInterval(seconds: number): string {
  const plural = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"}`;
  if (seconds % 3600 === 0) return `every ${plural(seconds / 3600, "hour")}`;
  if (seconds % 60 === 0) return `every ${plural(seconds / 60, "minute")}`;
  return `every ${plural(seconds, "second")}`;
}

export interface FormattedRun {
  /** The instant in the viewer's own zone. */
  local: string;
  /** The same instant in the schedule's zone, only when it differs from the viewer's. */
  inScheduleZone: string | null;
}

export function formatNextRun(
  iso: string,
  scheduleZone: string,
  viewerZone: string = viewerTimeZone()
): FormattedRun {
  // Show the second line only when the two zones really differ AT THIS
  // INSTANT: compare offsets, not names (Etc/UTC and UTC are the same clock).
  const date = new Date(iso);
  const viewerOffset = offsetOf(date, viewerZone);
  const scheduleOffset = offsetOf(date, scheduleZone);
  const same =
    scheduleZone === viewerZone || (viewerOffset !== null && viewerOffset === scheduleOffset);
  return {
    local: formatIn(iso, viewerZone, false),
    inScheduleZone: same ? null : formatIn(iso, scheduleZone, true),
  };
}

/**
 * "Tue 25 Nov, between 09:00 and 11:00 (America/New_York)": one upcoming window of a
 * schedule with a spread, read in the schedule's own zone - the
 * window the person typed. The two instants come from the backend.
 */
export function formatWindow(startIso: string, endIso: string, zone: string): string {
  const start = new Date(startIso);
  const end = new Date(endIso);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return startIso;
  const day = new Intl.DateTimeFormat(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    timeZone: zone,
  }).format(start);
  const clock = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: zone,
  });
  return `${day}, between ${clock.format(start)} and ${clock.format(end)} (${zone})`;
}

export interface NextRunLabel {
  /** Compact label: "09:00" (today), "Mon 09:00" (next 6 days), "24 Nov" (later; the year only when not this year), "due" (at or before now). */
  short: string;
  /** The moment in long form, e.g. "Monday, 24 November 2026 at 09:00" (punctuation is the viewer locale's). */
  when: string;
  /** Hover text: "Next run: <when>", or "Next run: due since <when>" when overdue. */
  full: string;
  /** True when the instant is at or before `now`. */
  due: boolean;
}

/** Y/M/D of `date` on the calendar of `timeZone`, as a day number comparable across zones. */
function calendarDay(date: Date, timeZone?: string): { day: number; year: number } {
  const parts = new Intl.DateTimeFormat("en-US", {
    year: "numeric",
    month: "numeric",
    day: "numeric",
    ...(timeZone ? { timeZone } : {}),
  }).formatToParts(date);
  const get = (type: string) => Number(parts.find((p) => p.type === type)?.value);
  const year = get("year");
  return { day: Math.round(Date.UTC(year, get("month") - 1, get("day")) / 86_400_000), year };
}

/**
 * The Workforce sidebar's next-run label, in the viewer's
 * locale and zone. Day boundaries are the viewer's calendar days, not 24-hour
 * windows. `now`, `locale` and `timeZone` are parameters so tests are
 * deterministic. Null for an unparseable instant.
 */
export function formatNextRunLabel(
  iso: string,
  now: Date = new Date(),
  locale?: string,
  timeZone?: string
): NextRunLabel | null {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  const zone = timeZone ? { timeZone } : {};
  const fmt = (opts: Intl.DateTimeFormatOptions) =>
    new Intl.DateTimeFormat(locale, { ...opts, ...zone }).format(date);
  const hour12 = (
    new Intl.DateTimeFormat(locale, { hour: "numeric" }).resolvedOptions() as {
      hourCycle?: string;
    }
  ).hourCycle;
  const hourStyle = hour12 === "h11" || hour12 === "h12" ? "numeric" : "2-digit";
  const time = fmt({ hour: hourStyle, minute: "2-digit" });
  const when = fmt({
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
    hour: hourStyle,
    minute: "2-digit",
  });
  const due = date.getTime() <= now.getTime();
  const full = due ? `Next run: due since ${when}` : `Next run: ${when}`;

  const target = calendarDay(date, timeZone);
  const today = calendarDay(now, timeZone);
  const diff = target.day - today.day;
  let short: string;
  if (due) short = "due";
  else if (diff <= 0) short = time;
  else if (diff <= 6) short = `${fmt({ weekday: "short" })} ${time}`;
  else {
    short = fmt({
      day: "numeric",
      month: "short",
      ...(target.year !== today.year ? { year: "numeric" } : {}),
    });
  }
  return { short, when, full, due };
}
