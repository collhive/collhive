import type { McpTestResult } from "@collhive/types";
import { CheckCircle2, XCircle } from "lucide-react";

export function TestResultBadge({ result }: { result: McpTestResult | null }) {
  if (!result) return null;
  if (result.reachable) {
    const toolPart = result.tool_count != null ? `${result.tool_count} tools, ` : "";
    return (
      <span className="flex items-center gap-1.5 text-xs" style={{ color: "var(--color-success)" }}>
        <CheckCircle2 size={13} /> Reachable — {toolPart}
        {result.latency_ms != null ? `${result.latency_ms}ms` : ""}
      </span>
    );
  }
  return (
    <span className="flex items-center gap-1.5 text-xs" style={{ color: "var(--color-error)" }}>
      <XCircle size={13} /> {result.error ?? "Unreachable"}
    </span>
  );
}
