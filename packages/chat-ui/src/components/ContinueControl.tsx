import { StepForward } from "lucide-react";

interface Props {
  /** True while any turn is pending — a Continue would overlap it. */
  disabled: boolean;
  onContinue: () => void;
  /** The tooltip while enabled: what Continue does here. */
  title: string;
}

/**
 * Continue: the primary action next to ↻ Retry. On a
 * cut-off answer it finishes the answer in the same bubble; on a failed turn
 * it carries on from the tool calls the attempt already made, none of them
 * run again. Inline and quiet like ↻ Retry (never a modal), accent text, 12px,
 * 600; disabled, not hidden, while a turn is pending. The caller decides
 * whether it shows at all (the latest turn, the server offering it).
 *
 * Accessibility: the icon is hidden from assistive tech (the button's name is
 * "Continue").
 */
export default function ContinueControl({ disabled, onContinue, title }: Props) {
  return (
    <div style={{ marginTop: 8 }}>
      <button
        type="button"
        disabled={disabled}
        aria-label="Continue"
        title={disabled ? "Wait for the current answer to finish" : title}
        onClick={onContinue}
        style={{
          padding: 0,
          border: "none",
          background: "transparent",
          color: "var(--color-accent-text)",
          fontSize: 12,
          fontWeight: 600,
          cursor: disabled ? "default" : "pointer",
          opacity: disabled ? 0.45 : 1,
        }}
      >
        <StepForward
          size={12}
          strokeWidth={1.8}
          aria-hidden="true"
          style={{ verticalAlign: "-2px" }}
        />{" "}
        Continue
      </button>
    </div>
  );
}
