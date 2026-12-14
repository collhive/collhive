import type { EmployeePersonaAutomation } from "@collhive/types";
import { Clock } from "lucide-react";
import { formatNextRunLabel } from "../scheduleFormat";

/**
 * One row in a persona's Running sub-list (Workforce sidebar): a liveness dot + name + either the
 * next run ("09:00", "Mon 09:00", "24 Nov", "due") or "paused".
 *
 * Deliberately a TWO-state simplification of `AutomationStatus`'s
 * four-value lifecycle (active/paused_reconsent/error/disabled), per
 * `EmployeePersonaAutomation`'s own docstring: "running" (green dot + the
 * viewer's-local next run) is exactly `enabled && status === "active"
 * && next_run_at` set; every other combination — disabled, erroring,
 * awaiting reconsent, or actively enabled but with no due schedule (e.g. a
 * webhook-only trigger) — renders as "paused" (attention dot). See
 * `UX.md`'s "Chat — Workforce sidebar: Running" for the
 * settled rationale.
 */
interface Props {
  automation: EmployeePersonaAutomation;
  onOpen: () => void;
}

export default function WorkforceRunningRow({ automation, onOpen }: Props) {
  const isRunning =
    automation.enabled && automation.status === "active" && automation.next_run_at != null;

  const next =
    isRunning && automation.next_run_at ? formatNextRunLabel(automation.next_run_at) : null;
  const needsApproval = automation.needs_tool_approval === true;
  const ariaLabel = `${
    next
      ? `Open automation ${automation.display_name}, ${next.due ? "due since" : "next run"} ${next.when}`
      : `Open automation ${automation.display_name}`
  }${needsApproval ? ", needs tool approval" : ""}`;

  return (
    <button
      type="button"
      onClick={onOpen}
      aria-label={ariaLabel}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        height: 20,
        padding: "0 4px",
        background: "none",
        border: "none",
        cursor: "pointer",
        textAlign: "left",
        fontFamily: "inherit",
        fontSize: 11.5,
        color: "var(--color-text-primary)",
      }}
    >
      <span
        style={{
          width: 6,
          height: 6,
          background: isRunning ? "var(--color-success)" : "var(--color-attention)",
          flexShrink: 0,
        }}
      />
      <span style={{ flex: 1, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
        {automation.display_name}
      </span>
      {needsApproval && (
        <span
          data-testid="needs-tool-approval"
          title="A step of this automation has a tool you have not approved"
          style={{
            fontSize: 9.5,
            color: "var(--color-attention)",
            fontFamily: "var(--font-mono)",
            flexShrink: 0,
            whiteSpace: "nowrap",
          }}
        >
          needs approval
        </span>
      )}
      {next ? (
        <span
          title={next.full}
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 3,
            fontSize: 9.5,
            color: "var(--color-text-secondary)",
            fontFamily: "var(--font-mono)",
            flexShrink: 0,
            whiteSpace: "nowrap",
          }}
        >
          <Clock size={10} strokeWidth={2} aria-hidden="true" data-testid="next-run-icon" />
          <span aria-hidden="true">{next.short}</span>
        </span>
      ) : (
        <span
          style={{
            fontSize: 9.5,
            color: "var(--color-text-secondary)",
            fontFamily: "var(--font-mono)",
            flexShrink: 0,
          }}
        >
          paused
        </span>
      )}
    </button>
  );
}
