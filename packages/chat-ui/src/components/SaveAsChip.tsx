import type { SaveAsSuggestion } from "@collhive/chat-core";
import {
  SAVE_AS_DISMISS_FAILED_TEXT,
  SAVE_AS_DISMISS_LABEL,
  saveAsLabel,
} from "@collhive/chat-core";
import { useId, useState } from "react";

interface Props {
  suggestion: SaveAsSuggestion;
  /** Sends `suggestion.request` as the employee's next message. */
  onUse: (request: string) => void;
  /** Hides the chip for this answer only (the server clears the stored suggestion). */
  onDismiss: () => Promise<void>;
}

/**
 * The "Save as a skill" / "Automate this" chip under the latest answer. The
 * request it would send is the tooltip and the button's accessible description; clicking
 * sends it as the employee's next message (the model then uses its own skill or automation
 * tools, with their ask card); the x hides the chip for this answer only. Never creates
 * anything itself.
 */
export default function SaveAsChip({ suggestion, onUse, onDismiss }: Props) {
  const descId = useId();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const label = saveAsLabel(suggestion.kind);

  async function dismiss() {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      await onDismiss();
    } catch {
      // The chip stays, with a line saying so; the employee may try again.
      setFailed(true);
      setBusy(false);
    }
  }

  return (
    <>
      <div
        data-testid="save-as-chip"
        style={{
          display: "inline-flex",
          alignItems: "stretch",
          alignSelf: "flex-start",
          margin: "10px 0 4px",
          border: "1px solid var(--color-border-accent)",
          background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
          fontSize: 12,
          maxWidth: "100%",
          position: "relative",
        }}
      >
        <button
          type="button"
          data-testid="save-as-chip-use"
          title={suggestion.request}
          aria-describedby={descId}
          onClick={() => onUse(suggestion.request)}
          style={{
            padding: "6px 10px",
            fontFamily: "inherit",
            fontSize: 12,
            fontWeight: 600,
            letterSpacing: "0.02em",
            color: "var(--color-text-primary)",
            background: "transparent",
            border: 0,
            borderRadius: 0,
            cursor: "pointer",
          }}
        >
          {label}
        </button>
        <span
          id={descId}
          style={{
            position: "absolute",
            width: 1,
            height: 1,
            margin: -1,
            overflow: "hidden",
            clip: "rect(0, 0, 0, 0)",
            whiteSpace: "nowrap",
          }}
        >
          {suggestion.request}
        </span>
        <button
          type="button"
          data-testid="save-as-chip-dismiss"
          aria-label={SAVE_AS_DISMISS_LABEL}
          title={SAVE_AS_DISMISS_LABEL}
          disabled={busy}
          onClick={() => void dismiss()}
          style={{
            padding: "6px 8px",
            fontFamily: "inherit",
            fontSize: 12,
            color: "var(--color-text-secondary)",
            background: "transparent",
            border: 0,
            borderLeft: "1px solid var(--color-border-accent)",
            borderRadius: 0,
            cursor: busy ? "default" : "pointer",
          }}
        >
          <span aria-hidden="true">×</span>
        </button>
      </div>
      {failed && (
        <div role="alert" style={{ marginTop: 2, fontSize: 12, color: "var(--color-error)" }}>
          {SAVE_AS_DISMISS_FAILED_TEXT}
        </div>
      )}
    </>
  );
}
