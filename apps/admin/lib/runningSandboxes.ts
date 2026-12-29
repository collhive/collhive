/**
 * The Running sandboxes page's constants and pure helpers.
 *
 * The server owns every row (`GET /api/admin/tools/environments/
 * sessions`: live sessions only, the computed expiry times included).
 * Nothing here derives a session's state; it only names it and words the
 * time left.
 */
import type { EnvironmentSessionSummary } from "@collhive/types";

/** How long after one read ends the next one starts. */
export const SANDBOX_POLL_INTERVAL_MS = 10_000;

/** After consecutive failed reads the wait doubles, never beyond this. */
export const SANDBOX_POLL_BACKOFF_MAX_MS = 60_000;

/**
 * How long after a sandbox ended its Activity can still grow (calls written
 * before the session id existed are attributed up to this long after the end;
 * the backend's `ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS`, 120). After it,
 * an ended sandbox's View page stops polling.
 */
export const SANDBOX_ACTIVITY_GRACE_MS = 120_000;

/** The delay before the next read after *failures* consecutive failed reads. */
export function sandboxPollDelay(failures: number): number {
  return Math.min(SANDBOX_POLL_INTERVAL_MS * 2 ** failures, SANDBOX_POLL_BACKOFF_MAX_MS);
}

/** What the page says when the list answers 404 (polling stops at once). */
export const SANDBOXES_GONE_MESSAGE =
  "The running-sandboxes list is not available on this server. Reload the page after updating.";

export const NO_SANDBOXES_MESSAGE = "No sandboxes are running.";

/** Shown instead of the empty state until a read has succeeded. */
export const SANDBOXES_NOT_LOADED_MESSAGE = "The running sandboxes could not be loaded.";

/** The server's 404 detail for an unknown session id (`environment_session_admin._NOT_FOUND`).
 * Any other 404 on a stop means the route itself is missing (an older backend). */
export const SESSION_NOT_FOUND_DETAIL = "Environment session not found";

export const STOP_UNAVAILABLE_MESSAGE =
  "Stopping sandboxes is not available on this server. Reload the page after updating.";

export const STOP_SANDBOX_DESCRIPTION =
  "Stop this sandbox? Everything in it is erased; the next call starts a new one.";

export const OWNER_KIND_LABEL: Record<EnvironmentSessionSummary["owner_kind"], string> = {
  conversation: "Conversation",
  automation_run: "Automation run",
};

/** An owner kind this build does not know (a newer server) shows raw. */
export function ownerLabel(kind: string): string {
  return OWNER_KIND_LABEL[kind as EnvironmentSessionSummary["owner_kind"]] ?? kind;
}

export interface SandboxEnd {
  /** When the sandbox ends on its own: the earlier of the two expiries (ISO). */
  at: string;
  /** Which limit that is. */
  because: "idle" | "lifetime";
}

export function sandboxEnd(
  s: Pick<EnvironmentSessionSummary, "idle_expires_at" | "lifetime_expires_at">
): SandboxEnd {
  return Date.parse(s.idle_expires_at) <= Date.parse(s.lifetime_expires_at)
    ? { at: s.idle_expires_at, because: "idle" }
    : { at: s.lifetime_expires_at, because: "lifetime" };
}

export const END_REASON_TITLE: Record<SandboxEnd["because"], string> = {
  idle: "Ends when it has been idle for the environment's idle timeout",
  lifetime: "Ends at the environment's maximum lifetime",
};

/** "in 12 minutes" / "in 1 hour" / "any moment" for the time from *now* to *iso*. */
export function untilLabel(iso: string, now: number = Date.now()): string {
  const minutes = Math.round((Date.parse(iso) - now) / 60_000);
  if (minutes < 1) return "any moment";
  if (minutes < 60) return `in ${minutes} minute${minutes === 1 ? "" : "s"}`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `in ${hours} hour${hours === 1 ? "" : "s"}`;
  const days = Math.round(hours / 24);
  return `in ${days} day${days === 1 ? "" : "s"}`;
}

/** The time of day a sandbox started, for telling two of them apart. */
export function startedTime(iso: string): string {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/** "Python sandbox" for "Python sandbox", "Python sandbox" for "Python" (no doubled word). */
export function sandboxName(environmentName: string): string {
  return /sandbox$/i.test(environmentName.trim()) ? environmentName : `${environmentName} sandbox`;
}

export const RESTART_DAEMONS_LABEL = "Restart background processes";

export const RESTART_SANDBOX_DAEMONS_DESCRIPTION =
  "Restart this sandbox's background processes? They stop and start again, so what they held in memory (sign-ins, open pages) is lost and the next call says so. The sandbox, its files and any command running stay.";

/** What names a sandbox under a confirm question: environment, user, start time. */
export function sandboxCaption(
  s: Pick<EnvironmentSessionSummary, "environment" | "user" | "started_at">
): string {
  return `${s.environment.display_name} · ${s.user.display_name} · started ${startedTime(s.started_at)}`;
}

/** The restart button's accessible name: which sandbox, whose, started when. */
export function restartDaemonsLabel(
  s: Pick<EnvironmentSessionSummary, "environment" | "user" | "started_at">
): string {
  return `${RESTART_DAEMONS_LABEL} of the ${sandboxName(s.environment.display_name)} of ${s.user.display_name}, started ${startedTime(s.started_at)}`;
}

/** The Stop button's accessible name: which sandbox, whose, started when. */
export function stopLabel(
  s: Pick<EnvironmentSessionSummary, "environment" | "user" | "started_at">
): string {
  return `Stop the ${sandboxName(s.environment.display_name)} of ${s.user.display_name}, started ${startedTime(s.started_at)}`;
}

// --- the sandbox View page and "Recently ended" ---

/** A sandbox's View page. */
export function sandboxViewHref(sessionId: string): string {
  return `/admin/tools/environments/sandboxes/${sessionId}`;
}

export const RUNNING_SANDBOXES_ROUTE = "/admin/tools/environments/sandboxes";

/** "Recently ended" rows per page (the server clamps it at 100). */
export const ENDED_SANDBOXES_PAGE_SIZE = 25;

export const NO_ENDED_SANDBOXES_MESSAGE = "No sandbox has ended in the last 7 days.";

export const SANDBOX_NOT_FOUND_MESSAGE = "This sandbox was not found. It may have been removed.";

export const SANDBOX_VIEW_GONE_MESSAGE =
  "The sandbox View page is not available on this server. Reload the page after updating.";

export const OLDER_VERSION_MESSAGE = "Started on an older version of this environment";

/** Why a sandbox ended, in plain words (`EnvironmentSessionEndReason`). */
export const ENDED_REASON_LABEL: Record<string, string> = {
  session_end: "The model ended it",
  idle: "It was idle for too long",
  lifetime: "It reached its maximum lifetime",
  force_stopped: "A command could not be stopped cleanly, so it was destroyed",
  conversation_deleted: "Its conversation was deleted",
  run_finished: "Its automation run finished",
  start_failed: "It could not be started",
  gone: "The runner no longer had it",
  environment_deleted: "Its environment was deleted",
  admin_stopped: "An administrator stopped it",
};

/** A reason this build does not know (a newer server) shows raw; none shows a dash. */
export function endedReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "Unknown";
  return ENDED_REASON_LABEL[reason] ?? reason;
}

/** "300 MB", "1.5 GB", "512 B": binary units, one decimal under 10. */
export function formatBytes(bytes: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const text = unit === 0 || value >= 10 ? Math.round(value).toString() : value.toFixed(1);
  return `${text} ${units[unit]}`;
}

/** A limit in plain words: "15 minutes", "2 hours", "90 seconds". */
export function limitLabel(seconds: number): string {
  if (seconds >= 3600 && seconds % 3600 === 0) {
    const h = seconds / 3600;
    return `${h} hour${h === 1 ? "" : "s"}`;
  }
  if (seconds >= 60 && seconds % 60 === 0) {
    const m = seconds / 60;
    return `${m} minute${m === 1 ? "" : "s"}`;
  }
  return `${seconds} second${seconds === 1 ? "" : "s"}`;
}

/** How long something has been running: "42 s", "3 min", "1 h 5 min", "2 d 3 h". */
export function runningFor(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h} h ${m % 60} min` : `${h} h`;
  const d = Math.floor(h / 24);
  return h % 24 ? `${d} d ${h % 24} h` : `${d} d`;
}

/** A call's duration: "25 ms", "1.2 s". */
export function durationLabel(ms: number): string {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

/** A percentage for a meter, clamped to 0-100. */
export function percentOf(used: number, limit: number): number {
  if (limit <= 0) return 0;
  return Math.max(0, Math.min(100, (used / limit) * 100));
}

/** The exact time of an event, for a tooltip and the activity lists. */
export function timeLabel(iso: string): string {
  return new Date(iso).toLocaleString([], {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** The View button's accessible name: which sandbox, whose, started when. */
export function viewLabel(
  s: Pick<EnvironmentSessionSummary, "environment" | "user" | "started_at">
): string {
  return `View the ${sandboxName(s.environment.display_name)} of ${s.user.display_name}, started ${startedTime(s.started_at)}`;
}
