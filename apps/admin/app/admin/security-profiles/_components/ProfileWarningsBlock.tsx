"use client";

import type { SecurityProfileWarning } from "@collhive/types";
import { AlertTriangle } from "lucide-react";

function describe(w: SecurityProfileWarning): string {
  if (w.kind === "allow_list_empty") {
    return "Allow only listed servers is on and the list is empty: no MCP server is reachable (its last allowed server may have been deleted).";
  }
  return w.kind === "unresolvable_deny"
    ? `Deny ${w.mcp_tool} on ${w.server_name}: the server no longer offers this tool, so the entry has no effect — the profile may be weaker than intended.`
    : `Allow ${w.mcp_tool} on ${w.server_name}: the tool is not in the server's current manifest, so it stays denied until it appears.`;
}

/**
 * Drift warnings on a security profile — computed by the
 * backend from each server's CURRENT manifest when the profile is read.
 */
export function ProfileWarningsBlock({ warnings }: { warnings: SecurityProfileWarning[] }) {
  if (warnings.length === 0) return null;
  return (
    <div
      role="status"
      data-agent-id="profile-warnings"
      className="flex flex-col gap-1 border px-3 py-2 text-xs"
      style={{
        borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
        background: "var(--pill-wash-attention)",
        color: "var(--color-text-primary)",
      }}
    >
      <span className="inline-flex items-center gap-1.5 font-semibold">
        <AlertTriangle size={13} style={{ color: "var(--color-attention)" }} />
        {warnings.length === 1 ? "1 warning" : `${warnings.length} warnings`}
      </span>
      <ul className="list-disc pl-5">
        {warnings.map((w) => (
          <li key={`${w.kind}-${w.list_kind ?? ""}-${w.mcp_server_id ?? ""}-${w.mcp_tool ?? ""}`}>
            {describe(w)}
          </li>
        ))}
      </ul>
    </div>
  );
}
