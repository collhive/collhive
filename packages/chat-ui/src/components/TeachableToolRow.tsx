import type { TeachableTool } from "@collhive/types";
import { chatPillStyle } from "../chatControlStyles";

/**
 * One checkbox row in the "Tools it may use" checklist. The classification
 * badge mirrors `apps/admin`'s admin `ClassificationBadge` wording/colors
 * exactly (`read-only` / `read/write`, success green vs. attention orange)
 * so the same resolved value reads identically on both surfaces.
 */
interface Props {
  tool: TeachableTool;
  checked: boolean;
  onToggle: () => void;
  isLast: boolean;
}

export default function TeachableToolRow({ tool, checked, onToggle, isLast }: Props) {
  const mutating = tool.classification === "read_write";
  return (
    <label
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        padding: "8px 14px",
        borderBottom: isLast ? "none" : "1px solid var(--color-border-dark)",
        cursor: "pointer",
      }}
    >
      <input
        type="checkbox"
        checked={checked}
        onChange={onToggle}
        aria-label={`Use tool ${tool.mcp_tool}`}
        style={{ accentColor: "var(--color-warm-authority)", width: 14, height: 14, margin: 0 }}
      />
      <span
        style={{
          flex: 1,
          fontSize: 12,
          fontFamily: "var(--font-mono)",
          color: "var(--color-text-primary)",
        }}
      >
        {tool.mcp_tool}
      </span>
      <span style={chatPillStyle(mutating ? "warn" : "success")}>
        {mutating ? "read/write" : "read-only"}
      </span>
    </label>
  );
}
