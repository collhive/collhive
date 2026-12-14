/**
 * The Employee Tool Calls search's filter state and its URL / request mapping
 * The URL query is the source of truth (`q`, `status`, `from`,
 * `to`; `from`/`to` are local dates, `YYYY-MM-DD`); absent dates mean the
 * server's default window (the last 30 days).
 */

/** Mirror of `AUDIT_SEARCH_DEFAULT_DAYS` / `AUDIT_SEARCH_MAX_RANGE_DAYS` in `backend/constants.py`
 * (not carried by codegen). The server enforces the limit; this only refuses before sending. */
export const DEFAULT_RANGE_DAYS = 30;
export const MAX_RANGE_DAYS = 90;
/** Mirror of `AUDIT_SEARCH_MIN_Q_LENGTH` / `AUDIT_SEARCH_MAX_Q_LENGTH`: under the minimum the
 * server has no trigram to use (422); the maximum bounds a URL-borne term. */
export const MIN_Q_LENGTH = 3;
export const MAX_Q_LENGTH = 200;

export const STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "success", label: "Success" },
  { value: "error", label: "Error" },
  { value: "rbac_denied", label: "RBAC Denied" },
  { value: "skill_unavailable", label: "Skill Unavailable" },
  { value: "policy_blocked", label: "Policy Blocked" },
  { value: "clarification_requested", label: "Clarification" },
];

export interface ToolCallsFilters {
  q: string;
  status: string;
  /** `YYYY-MM-DD`, "" = default */
  from: string;
  to: string;
}

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function parseDay(v: string): Date {
  const [y, m, d] = v.split("-").map(Number);
  return new Date(y, m - 1, d);
}

/** A real calendar day as `YYYY-MM-DD`, else "" (so `2026-02-31` is refused). */
function validDate(v: string | null): string {
  if (!v || !DATE_RE.test(v)) return "";
  return toDateInput(parseDay(v)) === v ? v : "";
}

export function filtersFromParams(params: { get(name: string): string | null }): ToolCallsFilters {
  const status = params.get("status") ?? "";
  return {
    q: (params.get("q") ?? "").slice(0, MAX_Q_LENGTH),
    status: STATUS_OPTIONS.some((o) => o.value === status) ? status : "",
    from: validDate(params.get("from")),
    to: validDate(params.get("to")),
  };
}

export function filtersToQueryString(f: ToolCallsFilters): string {
  const p = new URLSearchParams();
  if (f.q) p.set("q", f.q);
  if (f.status) p.set("status", f.status);
  if (f.from) p.set("from", f.from);
  if (f.to) p.set("to", f.to);
  return p.toString();
}

export function toDateInput(d: Date): string {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

function addDays(date: string, days: number): string {
  const d = parseDay(date);
  d.setDate(d.getDate() + days);
  return toDateInput(d);
}

function dayDiff(a: string, b: string): number {
  const [ay, am, ad] = a.split("-").map(Number);
  const [by, bm, bd] = b.split("-").map(Number);
  return Math.round((Date.UTC(by, bm - 1, bd) - Date.UTC(ay, am - 1, ad)) / 86_400_000);
}

/** The dates the pickers show: an unset end falls back to the default window. */
export function effectiveRange(f: ToolCallsFilters, today: Date = new Date()): [string, string] {
  const to = f.to || toDateInput(today);
  const from = f.from || addDays(to, -DEFAULT_RANGE_DAYS);
  return [from, to];
}

/** An inline message when the picked range cannot be sent, else null. */
export function rangeError(f: ToolCallsFilters, today: Date = new Date()): string | null {
  const [from, to] = effectiveRange(f, today);
  if (dayDiff(from, to) < 0) return "The start date must not be after the end date.";
  // Both days count: from..to inclusive is at most MAX_RANGE_DAYS days.
  if (dayDiff(from, to) + 1 > MAX_RANGE_DAYS) {
    return `The date range is limited to ${MAX_RANGE_DAYS} days. Narrow the dates.`;
  }
  return null;
}

/** Why the search cannot run yet (no request is sent), else null. */
export function blockedReason(f: ToolCallsFilters, today: Date = new Date()): string | null {
  const range = rangeError(f, today);
  if (range) return range;
  const q = f.q.trim();
  if (q && q.length < MIN_Q_LENGTH) return `Type at least ${MIN_Q_LENGTH} characters to search.`;
  return null;
}

/**
 * The request's query: names only; ALWAYS the local-day window the pickers show
 * (so picker and query agree, and `today` pinned at first load keeps page 2 from
 * shifting): from local midnight of the first day, up to (not including) local
 * midnight after the last day. `today` is the only clock read.
 */
export function requestParams(
  f: ToolCallsFilters,
  today: Date = new Date()
): { q?: string; status?: string; from: string; to: string } {
  const [from, to] = effectiveRange(f, today);
  const start = parseDay(from);
  let end = parseDay(addDays(to, 1));
  // A DST change inside the span can stretch it an hour past the server's limit.
  const cap = new Date(start.getTime() + MAX_RANGE_DAYS * 86_400_000);
  if (end > cap) end = cap;
  const out: { q?: string; status?: string; from: string; to: string } = {
    from: start.toISOString(),
    to: end.toISOString(),
  };
  const q = f.q.trim();
  if (q) out.q = q;
  if (f.status) out.status = f.status;
  return out;
}
