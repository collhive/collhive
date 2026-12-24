"use client";

import type { UserEffectiveAccess } from "@collhive/types";
import { detailLevelLabel } from "../../_lib/detailLevel";
import { AccessSources } from "./AccessSources";

/**
 * The answer detail level in force for a user and where it comes from: "In force: Technical —
 * direct", "In force: Plain — via the Finance group", or "In force: Not set". Always shown
 * (unlike the other effective lines, which hide a purely direct value), since the select above it
 * may be "Not set" while a group still gives a level.
 */
export function EffectiveDetailLevel({
  effective,
  agentId,
}: {
  effective: UserEffectiveAccess;
  agentId?: string;
}) {
  const level = effective.detail_level;
  return (
    <p className="text-xs" style={{ color: "var(--color-text-secondary)" }} data-agent-id={agentId}>
      In force: {detailLevelLabel(level?.level)}
      {level && (
        <>
          {" "}
          — <AccessSources sources={[level.source]} />
        </>
      )}
    </p>
  );
}
