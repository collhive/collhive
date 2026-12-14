import { RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";

interface Props {
  /**
   * The writes the failed turn had already dispatched (`Turn.wroteTools`,
   * `"<tool> (<server>)"`). Non-empty: the first click asks inline before
   * re-running anything. `null` — a reloaded turn whose writes
   * the server could not determine — asks a generic question instead.
   */
  wroteTools: string[] | null;
  /** True while any turn is pending — a retry would overlap it. */
  disabled: boolean;
  onRetry: () => void;
  /**
   * What is being re-run: a chat `"turn"` (default) or an
   * automation `"run"` — only the confirm's wording and the tooltip change.
   */
  subject?: "turn" | "run";
}

/**
 * ↻ Retry on a failed turn. Re-runs the stored prompt
 * as a new attempt; when the turn already ran a write, it first asks
 * "This turn already ran `x` — retry anyway?" inline (Retry / Cancel), never
 * a modal. The caller decides whether it shows at all (the latest turn,
 * a retryable failure).
 *
 * Accessibility: the ↻ glyph is hidden from assistive tech (the button's
 * label is "Retry"); the confirm's question is a polite live region; focus
 * moves to the confirm's first button when it opens, and back to ↻ Retry on
 * Cancel. While a turn is pending the confirm's Retry is disabled and can't
 * hold focus, so Cancel takes it instead — never dropped to `<body>`.
 */
export default function RetryControl({ wroteTools, disabled, onRetry, subject = "turn" }: Props) {
  const [confirming, setConfirming] = useState(false);
  const retryRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  // Where focus goes on the next render: into the confirm, or back to ↻.
  const focusNext = useRef<"confirm" | "retry" | null>(null);

  useEffect(() => {
    if (focusNext.current === "confirm") {
      // A disabled Retry can't take focus: fall back to Cancel.
      const target = confirmRef.current?.disabled ? cancelRef.current : confirmRef.current;
      target?.focus();
    }
    if (focusNext.current === "retry") retryRef.current?.focus();
    focusNext.current = null;
  });

  // A turn starting while the confirm is open disables its Retry, and the
  // browser drops a disabled button's focus to <body>: hand it to Cancel —
  // unless focus is already elsewhere (the composer that sent it).
  useEffect(() => {
    if (!confirming || !disabled) return;
    const active = document.activeElement;
    if (active === null || active === document.body || active === confirmRef.current) {
      cancelRef.current?.focus();
    }
  }, [confirming, disabled]);

  const linkButton = {
    padding: 0,
    border: "none",
    background: "transparent",
    color: "var(--color-accent-text)",
    fontSize: 12,
    fontWeight: 600,
    cursor: disabled ? "default" : "pointer",
    opacity: disabled ? 0.45 : 1,
  } as const;

  if (confirming) {
    return (
      <div
        data-testid="retry-confirm"
        style={{
          marginTop: 8,
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 10,
          fontSize: 12,
          color: "var(--color-text-secondary)",
        }}
      >
        {wroteTools === null ? (
          // A reloaded turn whose writes the server could not determine.
          <span aria-live="polite">This {subject} may already have run tools — retry anyway?</span>
        ) : (
          <span aria-live="polite">
            This {subject} already ran{" "}
            {wroteTools.map((tool, i) => (
              // Labels can repeat across servers' display names: key by place.
              // biome-ignore lint/suspicious/noArrayIndexKey: a fixed, server-given list
              <span key={i}>
                {i > 0 ? ", " : ""}
                <code style={{ fontSize: 11 }}>{tool}</code>
              </span>
            ))}{" "}
            — retry anyway?
          </span>
        )}
        <button
          ref={confirmRef}
          type="button"
          disabled={disabled}
          onClick={() => {
            setConfirming(false);
            onRetry();
          }}
          style={linkButton}
        >
          Retry
        </button>
        <button
          ref={cancelRef}
          type="button"
          onClick={() => {
            focusNext.current = "retry";
            setConfirming(false);
          }}
          style={{
            ...linkButton,
            color: "var(--color-text-secondary)",
            opacity: 1,
            cursor: "pointer",
          }}
        >
          Cancel
        </button>
      </div>
    );
  }

  return (
    <div style={{ marginTop: 8 }}>
      <button
        ref={retryRef}
        type="button"
        disabled={disabled}
        aria-label="Retry"
        title={
          disabled
            ? subject === "run"
              ? "Wait for the current run to finish"
              : "Wait for the current answer to finish"
            : subject === "run"
              ? "Run the automation again with the same input"
              : "Send this message again"
        }
        onClick={() => {
          if (wroteTools === null || wroteTools.length > 0) {
            focusNext.current = "confirm";
            setConfirming(true);
          } else onRetry();
        }}
        style={linkButton}
      >
        <RefreshCw
          size={12}
          strokeWidth={1.8}
          aria-hidden="true"
          style={{ verticalAlign: "-2px" }}
        />{" "}
        Retry
      </button>
    </div>
  );
}
