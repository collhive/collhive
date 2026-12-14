import { runWroteTools } from "@collhive/chat-core";
import type { AutomationRunOut } from "@collhive/types";
import {
  formatRunDateTime,
  formatStatusLabel,
  formatTokenUsage,
  runStatusColorToken,
} from "../runFormatting";
import AutomationRunRedoControls from "./AutomationRunRedoControls";

/**
 * One row of the "Recent runs" table: date/time, status word, token usage, and — only when
 * the run produced a delivery thread (`run.conversation_id`) —
 * "open thread ›"; a failed run with no thread instead shows its
 * sanitized `error` text on a second line.
 *
 * Status label/color, token, and date formatting all come from the
 * shared `runFormatting` module (previously each
 * an independent, already-drifted local copy: "error" rendered as
 * "failed" here but "error" in `DeliveryThreadStrip`, several statuses
 * lost their human wording, a `running` row painted the same error-red as
 * a genuine failure, and this component's own `formatRunDateTime` was a
 * byte-for-byte duplicate of `DeliveryThreadStrip`'s except for the
 * date/time separator). This table
 * draws "Mon 24 Aug · 09:00" (a middle-dot separator) — passed explicitly
 * as `formatRunDateTime`'s second argument — while the delivery-thread
 * strip draws "run Mon 24 Aug 09:00" (the function's default,
 * plain-space separator).
 */

interface Props {
  run: AutomationRunOut;
  onOpenThread: (conversationId: string) => void;
  /**
   * Retry / Continue of a failed run (`run.can_retry` /
   * `run.can_continue`, the server's decision). Absent, the row shows neither.
   */
  onRetry?: (run: AutomationRunOut) => void;
  onContinue?: (run: AutomationRunOut) => void;
  /** A Retry / Continue of this automation is already going. */
  redoDisabled?: boolean;
}

export default function AutomationRunHistoryRow({
  run,
  onOpenThread,
  onRetry,
  onContinue,
  redoDisabled = false,
}: Props) {
  const tokenLabel = formatTokenUsage(run.token_usage);
  return (
    <div
      data-testid={`run-history-row-${run.id}`}
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 4,
        padding: "10px 14px",
        borderBottom: "1px solid var(--color-border-dark)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
        <span
          style={{ width: 150, flexShrink: 0, fontSize: 12, color: "var(--color-text-primary)" }}
        >
          {formatRunDateTime(run.started_at, " · ")}
        </span>
        <span
          style={{
            width: 44,
            flexShrink: 0,
            fontSize: 11,
            fontFamily: "var(--font-mono)",
            color: runStatusColorToken(run.status),
          }}
        >
          {formatStatusLabel(run.status)}
        </span>
        <span
          style={{
            flex: 1,
            fontSize: 11,
            fontFamily: "var(--font-mono)",
            color: "var(--color-text-secondary)",
          }}
        >
          {tokenLabel ?? ""}
        </span>
        {run.conversation_id && (
          <button
            type="button"
            onClick={() => onOpenThread(run.conversation_id as string)}
            aria-label={`Open the thread for the run on ${formatRunDateTime(run.started_at, " · ")}`}
            style={{
              fontSize: 11,
              color: "var(--color-accent-text)",
              flexShrink: 0,
              background: "none",
              border: "none",
              cursor: "pointer",
              padding: 0,
            }}
          >
            open thread ›
          </button>
        )}
      </div>
      {/* An AI step's answer was cut off by the model's
          output limit — its partial output flowed on, so the run reads success. */}
      {(run.cut_off_steps ?? 0) > 0 && (
        <div
          data-testid={`run-history-cut-off-${run.id}`}
          style={{
            fontSize: 10,
            color: "var(--color-text-secondary)",
            lineHeight: 1.5,
            paddingLeft: 162,
          }}
        >
          {(run.cut_off_steps ?? 0) === 1
            ? "Cut off — one step's answer reached the model's length limit, so it may be incomplete."
            : `Cut off — ${run.cut_off_steps} steps' answers reached the model's length limit, so they may be incomplete.`}
        </div>
      )}
      {!run.conversation_id && run.error && (
        <div
          style={{
            fontSize: 11,
            color: "var(--color-text-secondary)",
            lineHeight: 1.5,
            paddingLeft: 162,
          }}
        >
          {run.error}
        </div>
      )}
      {/* Continue / ↻ Retry on a failed run, under the run's line. */}
      {(run.can_retry === true || run.can_continue === true) && (
        <div style={{ paddingLeft: 162 }}>
          <AutomationRunRedoControls
            canRetry={run.can_retry === true && !!onRetry}
            canContinue={run.can_continue === true && !!onContinue}
            wroteTools={runWroteTools(run.wrote, run.wrote_tools)}
            disabled={redoDisabled}
            onRetry={() => onRetry?.(run)}
            onContinue={() => onContinue?.(run)}
          />
        </div>
      )}
    </div>
  );
}
