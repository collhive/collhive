import type { AutomationBlockOut, AutomationStepOut, GraphValidationIssue } from "@collhive/types";
import { formatGraphIssueMessage } from "../automationBoardLogic";

interface Props {
  issues: GraphValidationIssue[];
  /** The draft's own steps at save time — used to resolve `issue.step_id` to a card title. */
  steps: AutomationStepOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> display name, for personal-skill steps. */
  personalSkillNames?: ReadonlyMap<string, string>;
}

/**
 * The v1 422 error panel — a plain list of
 * `GraphValidationIssue.message`s, each prefixed with the offending step's
 * card title when `step_id` resolves to one (`formatGraphIssueMessage`).
 * Pinning an issue directly onto its card/field is later polish.
 */
export default function AutomationGraphIssuesPanel({
  issues,
  steps,
  blockById,
  personalSkillNames,
}: Props) {
  if (issues.length === 0) return null;

  return (
    <div
      role="alert"
      style={{
        padding: "11px 12px",
        border: "1px solid var(--color-composer-danger-border)",
        borderRadius: 0,
        background: "var(--color-composer-danger-wash-09)",
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <span
        style={{
          fontFamily: "var(--font-composer-mono)",
          fontSize: 10,
          fontWeight: 600,
          letterSpacing: "0.04em",
          color: "var(--color-composer-danger-text)",
        }}
      >
        Couldn't save — {issues.length} issue{issues.length === 1 ? "" : "s"}
      </span>
      {/*
        The index is a deliberate uniqueness TIE-BREAKER below, not the
        primary key — two
        BYTE-IDENTICAL issues (same code/step_id/path_id/edge/message;
        reproduced by a fan-in target with two sources both missing
        output_key, which produce the exact same
        `missing_output_key_fan_in_source` message shape) collide on a
        content-only key. This list is always rebuilt from scratch on a
        fresh save attempt (no user-driven reordering to misidentify), so
        index-based disambiguation is safe here.
      */}
      <ul style={{ margin: 0, paddingLeft: 16, display: "flex", flexDirection: "column", gap: 3 }}>
        {issues.map((issue, index) => (
          <li
            // biome-ignore lint/suspicious/noArrayIndexKey: see the comment above the <ul>.
            key={`${index}:${issue.code}:${issue.step_id ?? ""}:${issue.path_id ?? ""}:${issue.edge ? `${issue.edge.from_step_id}>${issue.edge.to_step_id}:${issue.edge.outcome_key ?? ""}` : ""}:${issue.message}`}
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              lineHeight: 1.5,
              color: "var(--color-composer-danger-text)",
            }}
          >
            {formatGraphIssueMessage(issue, steps, blockById, personalSkillNames)}
          </li>
        ))}
      </ul>
    </div>
  );
}
