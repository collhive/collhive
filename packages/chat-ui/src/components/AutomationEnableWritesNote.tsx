import type { BlueprintOut } from "@collhive/types";

/**
 * Before enabling a template, what its steps could change. Each tool the
 * caller's own run of a step may call that makes changes is listed under its step; the caller
 * approves them for their own instance right after enabling (or later, from the automation's
 * page). Without an approval the automation still runs, and its writes are refused.
 */
export default function AutomationEnableWritesNote({ blueprint }: { blueprint: BlueprintOut }) {
  const steps = (blueprint.steps ?? [])
    .map((s, index) => ({
      key: s.id,
      title: `Step ${index + 1}`,
      tools: [
        ...new Set(
          (s.blocked_write_tools ?? [])
            .filter((t) => t.approval === "needs_approval" || t.approval === "approved")
            .map((t) => `${t.server}.${t.tool}`)
        ),
      ],
    }))
    .filter((s) => s.tools.length > 0);
  if (steps.length === 0) return null;
  return (
    <div
      data-testid="automation-enable-writes-note"
      style={{
        fontSize: 12,
        color: "var(--color-text-secondary)",
        lineHeight: 1.5,
        border: "1px solid var(--color-border-dark)",
        padding: "8px 10px",
      }}
    >
      <div style={{ fontWeight: 600, color: "var(--color-text-primary)" }}>
        This automation can make changes
      </div>
      <ul style={{ margin: "4px 0", paddingLeft: 16 }}>
        {steps.map((s) => (
          <li key={s.key}>{`${s.title}: ${s.tools.join(", ")}`}</li>
        ))}
      </ul>
      <div>
        You approve these tools for your own copy after you enable it. Until you do, it still runs,
        but its changes are refused.
      </div>
    </div>
  );
}
