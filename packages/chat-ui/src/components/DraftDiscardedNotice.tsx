import {
  DRAFT_DISCARDED_LABEL,
  UNDO_DRAFT_ARIA_LABEL,
  UNDO_DRAFT_LABEL,
} from "@collhive/chat-core";
import { useEffect, useRef } from "react";

/**
 * "Draft discarded · Undo" - shown in the draft pill's place for a few seconds
 * after the pill's ×. Undo is a real button; the spoken notice
 * comes from the engine's draftAnnouncement live region. Brand tokens only.
 */
interface Props {
  onUndo: () => void;
  /**
   * True while the pointer is over Undo, or the employee has moved focus onto it
   * themselves (Tab); the engine pauses its 8 s timer (WCAG 2.2.1). The focus the
   * notice moves to Undo on its own is not a hold: the timer runs, and Enter works
   * until it ends.
   */
  onHold: (held: boolean) => void;
}

export default function DraftDiscardedNotice({ onUndo, onHold }: Props) {
  const undoRef = useRef<HTMLButtonElement>(null);
  const focused = useRef(false);
  const hovered = useRef(false);
  const autoFocusing = useRef(false);
  const onHoldRef = useRef(onHold);
  onHoldRef.current = onHold;
  // Only a change of the hold is reported: letting go of a hold that never began
  // (blurring the automatic focus, say) must not restart the timer.
  const held = useRef(false);
  const report = () => {
    const next = focused.current || hovered.current;
    if (next === held.current) return;
    held.current = next;
    onHoldRef.current(next);
  };
  // Unmounting while held (a read brought the draft back under a hovering pointer,
  // say) must let the timer run again: the engine only clears its hold on its own exits.
  useEffect(
    () => () => {
      if (held.current) onHoldRef.current(false);
    },
    []
  );
  // The pill this replaces had focus: Undo takes it, so a keyboard user can reach it.
  // Only when focus was lost with the pill (on the page body): a click into the
  // composer meanwhile keeps its focus, so typing and Space are never hijacked.
  useEffect(() => {
    const active = document.activeElement;
    if (!active || active === document.body) {
      autoFocusing.current = true;
      undoRef.current?.focus();
      autoFocusing.current = false;
    }
  }, []);
  return (
    <div
      data-testid="draft-discarded"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: "8px 12px 0",
        fontSize: 11,
        color: "var(--color-text-secondary)",
      }}
    >
      <span>{DRAFT_DISCARDED_LABEL} ·</span>
      <button
        type="button"
        ref={undoRef}
        data-testid="draft-undo"
        aria-label={UNDO_DRAFT_ARIA_LABEL}
        onClick={onUndo}
        onFocus={() => {
          if (autoFocusing.current) return;
          focused.current = true;
          report();
        }}
        onBlur={() => {
          focused.current = false;
          report();
        }}
        onMouseEnter={() => {
          hovered.current = true;
          report();
        }}
        onMouseLeave={() => {
          hovered.current = false;
          report();
        }}
        style={{
          background: "none",
          border: "none",
          color: "var(--color-text-primary)",
          cursor: "pointer",
          fontFamily: "inherit",
          fontSize: "inherit",
          padding: 0,
          textDecoration: "underline",
        }}
      >
        {UNDO_DRAFT_LABEL}
      </button>
    </div>
  );
}
