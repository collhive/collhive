"use client";

import type { RemovedToolInUse } from "@collhive/types";
import { AlertTriangle } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";

function describeUses(entry: RemovedToolInUse): string {
  const skills = (entry.skills ?? []).map((s) => s.display_name);
  const profiles = (entry.profiles ?? []).map((p) => `${p.name} (${p.effect})`);
  const parts: string[] = [];
  if (skills.length) parts.push(`${skills.length === 1 ? "skill" : "skills"} ${skills.join(", ")}`);
  if (profiles.length) {
    parts.push(
      `${profiles.length === 1 ? "security profile" : "security profiles"} ${profiles.join(", ")}`
    );
  }
  return parts.join("; ");
}

/**
 * Shown under a native MCP server's row after Refresh Manifest when the new
 * manifest dropped tools that a shared skill declares or a security profile
 * names (`ManifestRefreshResult.removed_tools_in_use`). The
 * manifest was replaced anyway — this only tells the admin what now points
 * at a tool the server no longer lists. Inline and dismissible, never a
 * modal; renders nothing for an empty list.
 */
export function RemovedToolsInUseWarning({
  serverId,
  removed,
  onDismiss,
}: {
  serverId: string;
  removed: RemovedToolInUse[];
  onDismiss: () => void;
}) {
  if (removed.length === 0) return null;
  return (
    <div
      role="status"
      data-agent-id={`removed-tools-warning-${serverId}`}
      className="flex items-start justify-between gap-3 border px-4 py-2 text-xs"
      style={{
        borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
        background: "var(--pill-wash-attention)",
        color: "var(--color-text-primary)",
      }}
    >
      <div className="flex flex-col gap-1">
        <span className="inline-flex items-center gap-1.5 font-semibold">
          <AlertTriangle size={13} style={{ color: "var(--color-attention)" }} />
          {removed.length === 1
            ? "The refresh removed 1 tool that is still in use"
            : `The refresh removed ${removed.length} tools that are still in use`}
        </span>
        <ul className="list-disc pl-5">
          {removed.map((entry) => (
            <li key={entry.mcp_tool}>
              <span className="font-mono">{entry.mcp_tool}</span>: used by {describeUses(entry)}
            </li>
          ))}
        </ul>
      </div>
      <Btn
        variant="ghost"
        size="sm"
        data-agent-id={`btn-dismiss-removed-tools-${serverId}`}
        onClick={onDismiss}
      >
        Dismiss
      </Btn>
    </div>
  );
}
