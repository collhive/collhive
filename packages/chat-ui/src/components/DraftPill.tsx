import { DISCARD_DRAFT_LABEL, draftPillLabel } from "@collhive/chat-core";
import { X } from "lucide-react";
import { useEffect, useRef } from "react";

/**
 * The conversation's server-saved draft, above the composer where attachment
 * chips sit (part 2): "Draft: first words…" on a dashed border.
 * Clicking the pill puts the draft's text in the composer (replacing what is
 * there); the × discards the draft. Brand tokens only.
 */
interface Props {
  text: string;
  onLoad: () => void;
  onDiscard: () => void;
  /** Changes (to a non-zero number) when focus should move to the pill (after an Undo). */
  focusSignal?: number;
  /** The focus request was handled or declined (it is single-use). */
  onFocusHandled?: () => void;
}

export default function DraftPill({
  text,
  onLoad,
  onDiscard,
  focusSignal = 0,
  onFocusHandled,
}: Props) {
  const loadRef = useRef<HTMLButtonElement>(null);
  // biome-ignore lint/correctness/useExhaustiveDependencies: the signal is the trigger
  useEffect(() => {
    if (focusSignal <= 0) return;
    // Only when focus was lost with the Undo button (on the page body): never
    // pull it away from the composer the employee clicked into meanwhile.
    const active = document.activeElement;
    if (!active || active === document.body) loadRef.current?.focus();
    onFocusHandled?.();
  }, [focusSignal]);
  return (
    <div
      data-testid="draft-pill"
      style={{ display: "flex", alignItems: "center", gap: 8, padding: "8px 12px 0" }}
    >
      <span
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 8,
          minHeight: 24,
          maxWidth: "100%",
          padding: "0 8px",
          border: "1px dashed var(--color-text-secondary)",
          color: "var(--color-text-primary)",
          fontSize: 11,
        }}
      >
        <button
          type="button"
          ref={loadRef}
          data-testid="draft-pill-load"
          onClick={onLoad}
          style={{
            background: "none",
            border: "none",
            color: "inherit",
            cursor: "pointer",
            fontFamily: "inherit",
            fontSize: "inherit",
            padding: 0,
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
            textAlign: "left",
          }}
        >
          {draftPillLabel(text)}
        </button>
        <button
          type="button"
          data-testid="draft-pill-discard"
          onClick={onDiscard}
          aria-label={DISCARD_DRAFT_LABEL}
          style={{
            background: "none",
            border: "none",
            color: "var(--color-text-secondary)",
            cursor: "pointer",
            fontSize: 12,
            lineHeight: 1,
            padding: 0,
            flexShrink: 0,
          }}
        >
          <X size={12} aria-hidden="true" />
        </button>
      </span>
    </div>
  );
}
