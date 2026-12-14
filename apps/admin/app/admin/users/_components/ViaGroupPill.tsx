"use client";

import type { AccessSourceOut } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { groupSourcesOf } from "../_lib/accessSources";

/** The list's compact marker for a part a group grants ("Admin via group"); the title names the groups. */
export function ViaGroupPill({
  text,
  sources,
  agentId,
}: {
  text: string;
  sources: readonly AccessSourceOut[];
  agentId?: string;
}) {
  const names = groupSourcesOf(sources)
    .map((s) => s.group_name ?? "unnamed")
    .join(", ");
  return (
    <span title={`Via ${names}`} data-agent-id={agentId}>
      <Pill variant="muted">
        {text}
        <span className="sr-only"> ({names})</span>
      </Pill>
    </span>
  );
}
