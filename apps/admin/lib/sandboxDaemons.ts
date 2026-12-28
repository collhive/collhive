import type { PillVariant } from "@/app/admin/_components/Pill";

/** The states a sandbox's daemon reports (`backend/sandbox_runner/service_daemons.py`). */
const LABELS: Record<string, string> = {
  starting: "Starting",
  ready: "Ready",
  restarting: "Restarting",
  exhausted: "Out of restarts",
  stopped: "Stopped",
};

export function sandboxDaemonStateLabel(state: string): string {
  return LABELS[state] ?? state;
}

/** Ready is good; starting and restarting are in progress; out of restarts is an error. */
export function sandboxDaemonStateVariant(state: string): PillVariant {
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
