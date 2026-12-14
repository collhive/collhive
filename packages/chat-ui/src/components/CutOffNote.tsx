import { cutOffNote } from "@collhive/chat-core";
import ContinueControl from "./ContinueControl";
import RetryControl from "./RetryControl";

interface Props {
  /** The turn's `wroteTools`, for ↻ Retry's "already ran …" question. */
  wroteTools: string[] | null;
  /** Continue: passed only on the latest turn. Absent, no button. */
  onContinue?: () => void;
  /** ↻ Retry: passed only when `canOfferRetry`. Absent, no control. */
  onRetry?: () => void;
  /** True while any turn is pending: both controls show, disabled. */
  disabled: boolean;
  /** Why the last Continue failed — shown under the note. */
  error?: string;
  /** Why it was cut off: a `context_window` stop words the note differently (Retry
   * only); `stopped` is the employee's own Stop - "You stopped this answer". */
  reason?: "length" | "context_window" | "stopped";
  /** The answer cannot be read, so its "cut off" sentence is left out
   * (the bubble already says so) and only ↻ Retry remains. */
  quiet?: boolean;
}

/**
 * The note under an answer that ended on the model's output limit: "This answer was cut off — the model reached its length limit.",
 * (or, for a `context_window` stop, that the conversation is too long — with
 * ↻ Retry only) with **Continue** (finish it from where it stopped, appended to this same
 * bubble) and ↻ Retry (re-run the prompt). Inline, quiet, never a modal; the
 * controls appear only on the conversation's latest answer, the note itself
 * stays on an older one. A polite live region, so the note is announced when
 * a streamed answer ends cut off.
 */
export default function CutOffNote({
  wroteTools,
  onContinue,
  onRetry,
  disabled,
  error,
  reason,
  quiet,
}: Props) {
  return (
    <div data-testid="cut-off-note" style={{ marginTop: 8 }}>
      {!quiet && (
        <div
          aria-live="polite"
          style={{
            fontSize: 12,
            color: "var(--color-text-secondary)",
            fontStyle: "italic",
          }}
        >
          {cutOffNote(reason)}
        </div>
      )}
      {error && (
        <div role="alert" style={{ marginTop: 4, fontSize: 12, color: "var(--color-error)" }}>
          {error}
        </div>
      )}
      {(onContinue || onRetry) && (
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "flex-start",
            columnGap: 14,
          }}
        >
          {onContinue && (
            <ContinueControl
              disabled={disabled}
              onContinue={onContinue}
              title="Finish this answer"
            />
          )}
          {onRetry && (
            <RetryControl wroteTools={wroteTools} disabled={disabled} onRetry={onRetry} />
          )}
        </div>
      )}
    </div>
  );
}
