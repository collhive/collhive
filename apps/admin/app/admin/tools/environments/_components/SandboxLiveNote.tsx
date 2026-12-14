"use client";

import type { EnvironmentSessionLive } from "@collhive/types";

const STATE_TEXT: Record<Exclude<EnvironmentSessionLive["state"], "available">, string> = {
  starting: "The sandbox is starting; its resources and processes appear once it is up.",
  gone: "The sandbox is no longer running on the runner.",
  unavailable: "The sandbox runner could not be asked.",
  not_configured: "No sandbox runner is configured on this server.",
};

/**
 * Why the live parts (Resources, Processes) of the View page may be missing
 *the server's state, with its message when it has one. An
 * inline note, never an error page.
 */
export function SandboxLiveNote({ live }: { live: EnvironmentSessionLive }) {
  if (live.state === "available" && !live.message) return null;
  const text =
    live.state === "available" ? live.message : `${STATE_TEXT[live.state]} ${live.message ?? ""}`;
  return (
    <p
      className="text-xs"
      role="status"
      data-testid="sandbox-live-note"
      style={{ color: "var(--color-text-muted)" }}
    >
      {text?.trim()}
    </p>
  );
}
