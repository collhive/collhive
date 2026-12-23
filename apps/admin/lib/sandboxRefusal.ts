/**
 * A sandbox-size refusal's link to the runner whose maximum refused it. The server puts that
 * runner's `runner_id` beside the refusal's `code`, `field` and `message` (a `size_exceeds_runner`
 * 422); the portal shows the message with a link that opens the runner's edit panel.
 */

/** System → Sandbox runners with that runner's edit panel open. */
export function sandboxRunnerSettingsHref(runnerId: string): string {
  return `/admin/system?tab=sandbox-runners&runner=${encodeURIComponent(runnerId)}`;
}

/** The runner a failed write's 422 names, or null (no runner id, another refusal, no 422). */
export function refusalRunnerId(e: unknown): string | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const { runner_id: runnerId } = detail as { runner_id?: unknown };
  return typeof runnerId === "string" && runnerId ? runnerId : null;
}
