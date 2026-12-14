"use client";

import type { AccessSourceOut } from "@collhive/types";
import { groupSourcesOf } from "../_lib/accessSources";
import { AccessSources } from "./AccessSources";

/**
 * A short note under a direct control when turning it down will not change the result because a
 * group still grants it: "Still on through the Finance group". Renders nothing when
 * no group is among the sources.
 */
export function StillThroughNote({
  what,
  sources,
}: {
  what: string;
  sources: readonly AccessSourceOut[];
}) {
  if (groupSourcesOf(sources).length === 0) return null;
  return (
    <p className="text-xs" style={{ color: "var(--color-text-muted)" }} data-testid="still-note">
      {what} <AccessSources sources={sources} word="through" />
    </p>
  );
}
