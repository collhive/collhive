import type { StepToolAsksOut } from "@collhive/types";
import { useState } from "react";
import ConfirmModal from "./ConfirmModal";

interface Props {
  asks: StepToolAsksOut;
  busy?: boolean;
  /** A load/save failure, shown inline; it never blocks the graph save. */
  error?: string | null;
  /** The tools to approve for the step: the whole set (PUT replaces). */
  onApprove: (tools: { mcp_server_id: string; mcp_tool: string }[]) => void;
  onCancel: () => void;
}

const keyOf = (t: { mcp_server_id: string; mcp_tool: string }) =>
  `${t.mcp_server_id}\u0000${t.mcp_tool}`;

/**
 * The owner approves, once per step, the tools that make changes or ask before they
 * run. Nobody can click Approve in an unattended run, so a tool
 * the owner leaves unapproved is skipped and the run says so. Already-approved tools
 * start checked; new ones start unchecked. A webhook-triggered automation shows a
 * warning: outside content drives these tools. While the workspace does not allow
 * automations to write, the dialog says approvals do nothing for now.
 */
export default function AutomationToolApprovalDialog({
  asks,
  busy,
  error,
  onApprove,
  onCancel,
}: Props) {
  const [checked, setChecked] = useState<Set<string>>(
    () => new Set(asks.tools.filter((t) => t.approved).map(keyOf))
  );

  const toggle = (k: string) =>
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(k)) next.delete(k);
      else next.add(k);
      return next;
    });

  return (
    <ConfirmModal
      title="Approve tools for this step"
      description="These tools make changes, or ask for approval before they run. Nobody can approve them while this automation runs on its own, so approve the ones this step may use. A tool you leave unapproved is skipped, and the run says so."
      variant="primary"
      confirmLabel="Approve selected"
      cancelLabel="Not now"
      busy={busy}
      error={error ? <span role="alert">{error}</span> : undefined}
      onCancel={onCancel}
      onConfirm={() =>
        onApprove(
          asks.tools
            .filter((t) => checked.has(keyOf(t)))
            .map((t) => ({ mcp_server_id: t.mcp_server_id, mcp_tool: t.mcp_tool }))
        )
      }
    >
      {asks.writes_allowed === false && (
        <p role="status" data-testid="tool-approval-writes-off">
          Your workspace does not allow automations to write right now, so these approvals do
          nothing until an admin turns that back on.
        </p>
      )}
      {asks.webhook_triggered && (
        <p role="alert" data-testid="tool-approval-webhook-warning">
          This automation starts from a webhook, so content from outside can drive these tools.
          Approve only what you are sure about.
        </p>
      )}
      <ul style={{ listStyle: "none", padding: 0, margin: 0 }}>
        {asks.tools.map((t) => {
          const k = keyOf(t);
          return (
            <li key={k}>
              <label>
                <input type="checkbox" checked={checked.has(k)} onChange={() => toggle(k)} />{" "}
                {t.label} on {t.server}
              </label>{" "}
              <span data-testid="tool-approval-kind">
                ({t.writes ? "makes changes" : "asks before running"})
              </span>
            </li>
          );
        })}
      </ul>
    </ConfirmModal>
  );
}
