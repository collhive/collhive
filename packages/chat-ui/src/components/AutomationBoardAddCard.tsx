import { useRef } from "react";

interface Props {
  label: string;
  /** Armed state — the picker is open, opened FROM this column's "+". */
  armed: boolean;
  /**
   * True while a save is in flight — the
   * "+" renders disabled so a new insertion can never race the in-flight
   * save's already-captured draft snapshot. See `AutomationsScreen`'s
   * `frozen` wiring for the full rationale.
   */
  disabled?: boolean;
  /**
   * Arms (or disarms) this column — called exactly once per physical
   * interaction, from `onMouseDown` for a real click and from `onClick` as
   * the keyboard-activation (Enter/Space) fallback; see the component body
   * for why both are needed.
   */
  onClick: () => void;
}

/**
 * The per-column "+" add affordance. Live: clicking arms this column (opens
 * the block picker) — the dashed-accent "armed" styling the handoff
 * specifies, left inert for now.
 */
export default function AutomationBoardAddCard({ label, armed, disabled = false, onClick }: Props) {
  // Fired via `onMouseDown` rather than relying on `onClick` alone: `AutomationBoard`'s click-away listener
  // deselects on ANY non-card `mousedown` — this button included — via a
  // raw `document.addEventListener("mousedown", ...)`. DOM bubble-phase
  // dispatch guarantees a listener on THIS button (registered lower in the
  // tree) runs before that ancestor `document` listener for the SAME
  // `mousedown` event — a guarantee that holds independent of React's own
  // render/commit scheduling, unlike reading state from `onClick` (which
  // fires as a separate, later event and could already observe the
  // click-away's deselect). `onClick` calling the SAME `onClick` prop is
  // kept as the fallback for keyboard activation (Enter/Space fires `click`
  // directly, with no preceding `mousedown` — and with no `mousedown` there
  // is no click-away race to guard against, so a direct read there is
  // already correct); `handledRef` stops a real mouse click from arming
  // twice (`mousedown` then `click`, same physical interaction).
  const handledRef = useRef(false);

  return (
    <button
      type="button"
      onMouseDown={() => {
        handledRef.current = true;
        onClick();
      }}
      onClick={() => {
        if (handledRef.current) {
          handledRef.current = false;
          return;
        }
        onClick();
      }}
      disabled={disabled}
      aria-pressed={armed}
      style={{
        padding: "10px 12px",
        border: armed
          ? "1.5px dashed var(--color-composer-accent)"
          : "1px dashed var(--color-composer-border)",
        borderRadius: 0,
        background: armed ? "var(--color-composer-accent-wash-05)" : "none",
        fontFamily: "var(--font-composer-sans)",
        fontSize: 11.5,
        fontWeight: 500,
        color: armed ? "var(--color-composer-accent-text)" : "var(--color-composer-text-dim-2)",
        opacity: disabled ? 0.5 : 1,
        cursor: disabled ? "not-allowed" : "pointer",
        textAlign: "left",
      }}
    >
      {label}
    </button>
  );
}
