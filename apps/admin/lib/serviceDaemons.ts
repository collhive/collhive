import type { ServiceDaemonDefinition, ServiceDaemonStatus } from "@collhive/types";
import type { PillVariant } from "@/app/admin/_components/Pill";
import { untilLabel } from "@/lib/runningSandboxes";

/**
 * Pure helpers behind a service's Daemons section (the Status tab) and the Publish confirm's
 * daemon changes. The backend is `backend/services/service_daemon_status.py`.
 */

export type DaemonState = ServiceDaemonStatus["state"];

const STATE_LABEL: Record<DaemonState, string> = {
  starting: "Starting",
  ready: "Ready",
  restarting: "Restarting",
  exhausted: "Out of restarts",
  stopped: "Stopped",
  not_running: "Not running",
  unknown: "Unknown",
};

export function daemonStateLabel(state: DaemonState): string {
  return STATE_LABEL[state];
}

/** Ready is good; restarting and starting are in progress; out of restarts is an error. */
export function daemonStateVariant(state: DaemonState): PillVariant {
  switch (state) {
    case "ready":
      return "success";
    case "exhausted":
      return "error";
    case "restarting":
      return "warn";
    case "starting":
      return "accent-outline";
    default:
      return "muted";
  }
}

/** "port 8888, up to 60 s" or "command /srv/check, up to 60 s"; "none" without a check. The wait
 * is the API's (it always fills the default in); it is left out if absent rather than guessed. */
export function readyText(ready: ServiceDaemonDefinition["ready"]): string {
  if (!ready) return "none (ready once started)";
  const what =
    ready.port != null ? `port ${ready.port}` : `command ${(ready.command ?? []).join(" ")}`;
  return ready.timeout_seconds != null ? `${what}, up to ${ready.timeout_seconds} s` : what;
}

/** The daemon's limits: memory and processes added on top of the container's, and its restart rule. */
export function limitsText(d: ServiceDaemonDefinition): string {
  const restart = d.restart === "never" ? "never restarted" : "restarted on failure";
  return `${d.memory_mib} MiB memory, ${d.max_processes} processes, ${restart}`;
}

/** "... Calls run without it. It is retried in 25 minutes, or sooner after a new version or a restart." */
export function failedNotice(
  failedUntil: string | null | undefined,
  now: number = Date.now()
): string {
  const label = failedUntil ? untilLabel(failedUntil, now) : "any moment";
  const retry = label === "any moment" ? "shortly" : label;
  return `CollHive gave up on this daemon: it ran out of restarts again in a fresh container. Calls run without it. It is retried ${retry}, or sooner after a new published version or a restart.`;
}

export interface DaemonChanges {
  added: string[];
  removed: string[];
  changed: string[];
}

/** The daemons *next* adds, removes or changes against *current* (by name, by definition). */
export function daemonChanges(
  next: readonly ServiceDaemonDefinition[] | null | undefined,
  current: readonly ServiceDaemonDefinition[] | null | undefined
): DaemonChanges {
  const before = new Map((current ?? []).map((d) => [d.name, d]));
  const after = new Map((next ?? []).map((d) => [d.name, d]));
  return {
    added: [...after.keys()].filter((n) => !before.has(n)),
    removed: [...before.keys()].filter((n) => !after.has(n)),
    changed: [...after.keys()].filter((n) => {
      const b = before.get(n);
      const a = after.get(n);
      return b && a && JSON.stringify(b) !== JSON.stringify(a);
    }),
  };
}

export function hasDaemonChanges(c: DaemonChanges): boolean {
  return c.added.length + c.removed.length + c.changed.length > 0;
}

/** The output's last *max* lines (the log is already the end of the daemon's output). */
export function lastLines(log: string, max = 200): string {
  const lines = log.split("\n");
  return lines.length <= max ? log : lines.slice(-max).join("\n");
}
