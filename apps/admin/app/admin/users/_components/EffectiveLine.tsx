"use client";

import type { AccessSourceOut } from "@collhive/types";
import { hasGroupSource } from "../_lib/accessSources";
import { AccessSources } from "./AccessSources";

/**
 * One effective part of a user's access with where it comes from, e.g. "In force: Contractors —
 * via the Contractors group". Renders nothing unless a group is among the sources, so
 * a user in no group looks as before.
 */
export function EffectiveLine({
  label,
  sources,
  agentId,
}: {
  label: string;
  sources: readonly AccessSourceOut[];
  agentId?: string;
}) {
  if (!hasGroupSource(sources)) return null;
  return (
    <p className="text-xs" style={{ color: "var(--color-text-secondary)" }} data-agent-id={agentId}>
      {label} — <AccessSources sources={sources} />
    </p>
  );
}
