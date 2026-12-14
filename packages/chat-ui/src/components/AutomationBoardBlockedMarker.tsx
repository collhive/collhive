import type { BlockedWriteTool } from "@collhive/types";
import AutomationBoardApprovalMarker from "./AutomationBoardApprovalMarker";
import AutomationBoardWritesBadge from "./AutomationBoardWritesBadge";

/**
 * The inline "blocked — writes" marker: a step whose run would
 * reach a tool the read-only ceiling blocks —
 * `AutomationStepOut.blocked_write_tools` is non-empty.
 *
 * The server names the tools behind it — the
 * step skill's declared ones, and the tools the persona the step runs as
 * attaches ("Finance attaches gmail.send"). With no names the marker keeps
 * its original single line.
 */
/** One marker line per distinct tool: who reaches it (the admin composer's worst case lists one tool once, with every persona
 * attaching it, rather than once per persona). */
function groupTools(tools: BlockedWriteTool[]) {
  const lines: { key: string; text: string }[] = [];
  const byTool = new Map<string, { skill: boolean; personas: string[] }>();
  const order: string[] = [];
  for (const t of tools) {
    const name = `${t.server}.${t.tool}`;
    let entry = byTool.get(name);
    if (!entry) {
      entry = { skill: false, personas: [] };
      byTool.set(name, entry);
      order.push(name);
    }
    if (t.via === "skill") entry.skill = true;
    else entry.personas.push(t.persona_name ?? "The persona");
  }
  for (const name of order) {
    const entry = byTool.get(name);
    if (!entry) continue;
    if (entry.skill) lines.push({ key: `skill:${name}`, text: `the skill declares ${name}` });
    if (entry.personas.length > 0) {
      const verb = entry.personas.length === 1 ? "attaches" : "attach";
      lines.push({ key: `persona:${name}`, text: `${entry.personas.join(", ")} ${verb} ${name}` });
    }
  }
  return { count: order.length, lines };
}

export default function AutomationBoardBlockedMarker({
  tools = [],
}: {
  tools?: BlockedWriteTool[];
}) {
  const { count, lines } = groupTools(tools);
  // The admin's authoring view of a template: a "Writes" badge, approved by each enabler.
  if (tools.some((t) => t.approval === "per_enabler")) {
    return <AutomationBoardWritesBadge tools={tools} />;
  }
  if (tools.some((t) => t.approval)) return <AutomationBoardApprovalMarker tools={tools} />;
  const textStyle = {
    fontFamily: "var(--font-composer-mono)",
    fontSize: 9,
    lineHeight: 1.3,
    color: "var(--color-composer-danger-text)",
  } as const;
  return (
    <div
      data-testid="automation-blocked-marker"
      style={{
        marginTop: 8,
        padding: "4px 7px",
        border: "1px solid var(--color-composer-danger-border)",
        borderRadius: 0,
        background: "var(--color-composer-danger-wash-09)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
        <span
          style={{
            width: 5,
            height: 5,
            borderRadius: 0,
            background: "var(--color-composer-danger)",
            flexShrink: 0,
          }}
        />
        <span style={textStyle}>
          {count === 0
            ? "1 skill blocked — writes"
            : `${count} tool${count === 1 ? "" : "s"} blocked — writes (read-only)`}
        </span>
      </div>
      {lines.length > 0 && (
        <ul style={{ margin: "3px 0 0 11px", padding: 0, listStyle: "none" }}>
          {lines.map((l) => (
            <li key={l.key} style={textStyle}>
              {l.text}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
