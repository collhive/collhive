import type { EnvironmentStatusFrame } from "@collhive/types";
import type { EnvironmentStart } from "./types";

/**
 * The employee chat's "Starting «…» environment…" line.
 * One copy of the reducer and the wording for web, desktop and mobile.
 */

/**
 * Fold a frame into the turn's starts, keyed by the environment's id (the
 * display name when the frame has none): `starting` adds (or restarts) its
 * entry, `failed` turns it into the error note, `ready` removes it. An
 * unknown state changes nothing. Entries keep the order their first frame
 * arrived in.
 */
export function applyEnvironmentStatus(
  current: EnvironmentStart[] | undefined,
  frame: Pick<EnvironmentStatusFrame, "environment_id" | "environment" | "state" | "message">
): EnvironmentStart[] | undefined {
  const list = current ?? [];
  const key = frame.environment_id || frame.environment;
  if (frame.state === "ready") {
    const next = list.filter((e) => e.key !== key);
    return next.length ? next : undefined;
  }
  if (frame.state !== "starting" && frame.state !== "failed") return current;
  const entry: EnvironmentStart = {
    key,
    environment: frame.environment,
    state: frame.state,
    ...(frame.state === "failed" && frame.message ? { message: frame.message } : {}),
  };
  return list.some((e) => e.key === key)
    ? list.map((e) => (e.key === key ? entry : e))
    : [...list, entry];
}

/** The line's text for one start. */
export function environmentLine(start: EnvironmentStart): string {
  if (start.state === "failed") {
    return start.message || `The «${start.environment}» environment couldn't start.`;
  }
  return `Starting «${start.environment}» environment…`;
}
