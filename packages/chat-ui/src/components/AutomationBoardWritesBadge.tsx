import type { BlockedWriteTool } from "@collhive/types";

/**
 * The admin's "Writes" badge on a blueprint step. It names the tools the
 * step could call that make changes, grouped by the persona that attaches them (plus the
 * ones its skill declares). Informational: nobody approves them here - each employee who
 * enables the template approves them for their own instance, and an edit of the step clears
 * those approvals.
 */
export default function AutomationBoardWritesBadge({ tools }: { tools: BlockedWriteTool[] }) {
  const groups = new Map<string, string[]>();
  for (const t of tools) {
    const label = t.via === "skill" ? "The skill declares" : (t.persona_name ?? "The persona");
    const list = groups.get(label) ?? [];
    const name = `${t.server}.${t.tool}`;
    if (!list.includes(name)) list.push(name);
    groups.set(label, list);
  }
  return (
    <div
      data-testid="automation-writes-badge"
      style={{
        marginTop: 8,
        padding: "4px 7px",
        border: "1px solid var(--color-composer-border)",
        borderRadius: 0,
        fontFamily: "var(--font-composer-mono)",
        fontSize: 9,
        lineHeight: 1.3,
        color: "var(--color-composer-text-dim-2)",
      }}
    >
      <div style={{ fontWeight: 600 }}>Writes</div>
      <ul style={{ margin: "3px 0 0 0", padding: 0, listStyle: "none" }}>
        {[...groups.entries()].map(([label, names]) => (
          <li key={label} data-testid="automation-writes-badge-group">
            {`${label}: ${names.join(", ")}`}
          </li>
        ))}
      </ul>
      <div style={{ marginTop: 3 }}>
        Each employee who enables it approves these for themselves.
      </div>
    </div>
  );
}
