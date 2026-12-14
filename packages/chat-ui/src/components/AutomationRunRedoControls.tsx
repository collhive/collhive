import ContinueControl from "./ContinueControl";
import RetryControl from "./RetryControl";

interface Props {
  canRetry: boolean;
  canContinue: boolean;
  /**
   * The writes the failed run had already made (`"<tool> (<server>)"`,
   * `"chat delivery"`, `"webhook delivery"`). Non-empty: the first click on
   * ↻ Retry asks inline before running again. `null`: unknown — asks a
   * generic question.
   */
  wroteTools: string[] | null;
  /** True while a Retry / Continue of this automation is already going. */
  disabled: boolean;
  onRetry: () => void;
  onContinue: () => void;
}

/**
 * Continue and ↻ Retry on a FAILED automation run:
 * the same two controls as a failed chat turn, with the same meaning. Retry
 * runs the automation as it is now with the original input (asking first when
 * the run already wrote); Continue keeps the steps that finished and resumes
 * the failed step from the tool calls it made — it repeats nothing, so it asks
 * nothing. The server decides which are offered (`can_retry` / `can_continue`).
 * Shown on the run's row in Recent runs and under the failure message in its
 * delivery thread.
 */
export default function AutomationRunRedoControls({
  canRetry,
  canContinue,
  wroteTools,
  disabled,
  onRetry,
  onContinue,
}: Props) {
  if (!canRetry && !canContinue) return null;
  return (
    <div
      data-testid="run-redo-controls"
      style={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", columnGap: 14 }}
    >
      {canContinue && (
        <ContinueControl
          disabled={disabled}
          onContinue={onContinue}
          title="Keep the steps that finished and carry on from the tool calls already made"
        />
      )}
      {canRetry && (
        <RetryControl subject="run" wroteTools={wroteTools} disabled={disabled} onRetry={onRetry} />
      )}
    </div>
  );
}
