import type { AutomationToolApprovals as Approvals } from "../useAutomationToolApprovals";
import AutomationToolApprovalDialog from "./AutomationToolApprovalDialog";
import AutomationToolApprovalHint from "./AutomationToolApprovalHint";

/**
 * The hint "Needs tool approval" and the approval dialog of an own automation's steps
 *driven by `useAutomationToolApprovals`. Shared by the composer and
 * the automation's page.
 */
export default function AutomationToolApprovals({
  approvals,
  showEntries = false,
}: {
  approvals: Approvals;
  /** List every step with a tool to approve (the page); the composer has it in the step panel. */
  showEntries?: boolean;
}) {
  return (
    <>
      <AutomationToolApprovalHint steps={approvals.hintSteps} onOpen={approvals.openStep} />
      {showEntries && approvals.toolSteps.length > 0 && (
        <div
          data-testid="tool-approvals-entries"
          style={{ display: "flex", gap: 10, flexWrap: "wrap", fontSize: 11, marginBottom: 8 }}
        >
          {approvals.toolSteps.map((s) => (
            <button
              key={s.stepId}
              type="button"
              data-testid="tool-approvals-entry"
              onClick={() => approvals.openStep(s.stepId)}
              style={{
                font: "inherit",
                color: "var(--color-accent-text)",
                background: "none",
                border: "none",
                padding: 0,
                cursor: "pointer",
                textDecoration: "underline",
              }}
            >
              {`Tool approvals, ${s.title}`}
            </button>
          ))}
        </div>
      )}
      {approvals.open && (
        <AutomationToolApprovalDialog
          key={approvals.open.stepId}
          asks={approvals.open.asks}
          busy={approvals.busy}
          error={approvals.error}
          onApprove={(tools) => void approvals.approve(tools)}
          onCancel={approvals.close}
        />
      )}
    </>
  );
}
