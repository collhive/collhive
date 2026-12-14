import type { BlockedWriteTool } from "@collhive/types";

/**
 * On a step of an employee's OWN automation (writes allowed by the
 * workspace) each write tool carries `approval`: the owner's go-ahead for THIS step.
 * "Needs approval" tools are refused by a run until approved; "approved" ones run.
 */
export default function AutomationBoardApprovalMarker({ tools }: { tools: BlockedWriteTool[] }) {
  const names = (state: "needs_approval" | "approved") => [
    ...new Set(tools.filter((t) => t.approval === state).map((t) => `${t.server}.${t.tool}`)),
  ];
  const needs = names("needs_approval");
  const approved = names("approved");
  return (
    <div
      data-testid="automation-writes-marker"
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
      {needs.length > 0 && (
        <div data-testid="automation-writes-needs-approval">
          {`Writes, needs approval: ${needs.join(", ")}`}
        </div>
      )}
      {approved.length > 0 && (
        <div data-testid="automation-writes-approved">{`Writes, approved: ${approved.join(", ")}`}</div>
      )}
    </div>
  );
}
