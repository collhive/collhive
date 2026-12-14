/**
 * Pure schedule-preset logic for the schedule editor.
 *
 * Every preset the editor offers (Daily, Weekly, Monthly) is saved as a plain
 * 5-field cron expression; `parseCronToPreset` recognises those exact shapes
 * when a saved schedule is re-opened, and anything else stays a Custom
 * expression with its raw text kept. This module never works out run times or
 * descriptions - the backend preview endpoint is the only describer.
 */

export type SchedulePreset =
  | { kind: "daily"; time: string }
  | {
      kind: "weekly" /** cron day numbers, 0 = Sunday .. 6 = Saturday */;
      days: number[];
      time: string;
    }
  | { kind: "monthly"; day: number; time: string }
  | { kind: "custom"; cron: string };

export type PresetKind = SchedulePreset["kind"];

/** Mon..Sun, as cron day numbers (Sunday is 0). */
export const WEEK_DAYS: { cron: number; short: string; long: string }[] = [
  { cron: 1, short: "Mon", long: "Monday" },
  { cron: 2, short: "Tue", long: "Tuesday" },
  { cron: 3, short: "Wed", long: "Wednesday" },
  { cron: 4, short: "Thu", long: "Thursday" },
  { cron: 5, short: "Fri", long: "Friday" },
  { cron: 6, short: "Sat", long: "Saturday" },
  { cron: 0, short: "Sun", long: "Sunday" },
];

export const WEEKDAYS = [1, 2, 3, 4, 5];
export const WEEKENDS = [6, 0];

export const DEFAULT_TIME = "09:00";

function parseTime(time: string): { hour: number; minute: number } | null {
  const m = /^(\d{1,2}):(\d{2})$/.exec(time.trim());
  if (!m) return null;
  const hour = Number(m[1]);
  const minute = Number(m[2]);
  if (hour > 23 || minute > 59) return null;
  return { hour, minute };
}

export function formatTime(hour: number, minute: number): string {
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
}

/** Sorted, de-duplicated cron day list, runs of 3+ collapsed to `a-b`. */
function formatDays(days: number[]): string {
  const sorted = [...new Set(days)].sort((a, b) => a - b);
  const parts: string[] = [];
  let i = 0;
  while (i < sorted.length) {
    let j = i;
    while (j + 1 < sorted.length && sorted[j + 1] === sorted[j] + 1) j++;
    if (j - i >= 2) parts.push(`${sorted[i]}-${sorted[j]}`);
    else for (let k = i; k <= j; k++) parts.push(String(sorted[k]));
    i = j + 1;
  }
  return parts.join(",");
}

/**
 * The cron a preset saves as, or "" while the preset is incomplete (a weekly
 * schedule with no day picked, an unreadable time). "" never saves.
 */
export function presetToCron(preset: SchedulePreset): string {
  if (preset.kind === "custom") return preset.cron.trim();
  const t = parseTime(preset.time);
  if (!t) return "";
  const head = `${t.minute} ${t.hour}`;
  if (preset.kind === "daily") return `${head} * * *`;
  if (preset.kind === "monthly") {
    if (!Number.isInteger(preset.day) || preset.day < 1 || preset.day > 31) return "";
    return `${head} ${preset.day} * *`;
  }
  if (preset.days.length === 0) return "";
  const days = new Set(preset.days);
  if (days.size === 7) return `${head} * * *`;
  return `${head} * * ${formatDays(preset.days)}`;
}

function parseDays(field: string): number[] | null {
  const days = new Set<number>();
  for (const token of field.split(",")) {
    const range = /^(\d)(?:-(\d))?$/.exec(token);
    if (!range) return null;
    const from = Number(range[1]);
    const to = range[2] === undefined ? from : Number(range[2]);
    if (from > 7 || to > 7 || from > to) return null;
    for (let d = from; d <= to; d++) days.add(d === 7 ? 0 : d);
  }
  return [...days].sort((a, b) => a - b);
}

/**
 * Recognises the exact shapes `presetToCron` writes (plus equivalents such as
 * `1,2,3,4,5` or `7` for Sunday). Anything else - steps, month fields, names,
 * a day-of-month together with a weekday - is `custom`, raw text kept.
 */
export function parseCronToPreset(cron: string): SchedulePreset {
  const raw = cron.trim();
  const custom: SchedulePreset = { kind: "custom", cron: raw };
  const fields = raw.split(/\s+/);
  if (fields.length !== 5) return custom;
  const [minute, hour, dom, month, dow] = fields;
  if (!/^\d{1,2}$/.test(minute) || !/^\d{1,2}$/.test(hour) || month !== "*") return custom;
  const h = Number(hour);
  const m = Number(minute);
  if (h > 23 || m > 59) return custom;
  const time = formatTime(h, m);
  if (dom === "*" && dow === "*") return { kind: "daily", time };
  if (dom === "*") {
    const days = parseDays(dow);
    if (!days || days.length === 0) return custom;
    return { kind: "weekly", days, time };
  }
  if (dow === "*" && /^\d{1,2}$/.test(dom)) {
    const day = Number(dom);
    if (day >= 1 && day <= 31) return { kind: "monthly", day, time };
  }
  return custom;
}

/** The time of a preset, if it has one - used to carry it across a mode switch. */
export function presetTime(preset: SchedulePreset): string | null {
  return preset.kind === "custom" ? null : preset.time;
}

/** Switches the preset kind, keeping the time (and, for custom, the cron) already chosen. */
export function switchPresetKind(current: SchedulePreset, kind: PresetKind): SchedulePreset {
  if (current.kind === kind) return current;
  const time = presetTime(current) ?? DEFAULT_TIME;
  if (kind === "daily") return { kind, time };
  if (kind === "weekly") return { kind, days: [...WEEKDAYS], time };
  if (kind === "monthly") return { kind, day: 1, time };
  return { kind: "custom", cron: presetToCron(current) };
}
