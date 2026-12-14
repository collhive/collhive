import { PROMPT_HISTORY_BUTTON_LABEL } from "@collhive/chat-core";
import { History } from "lucide-react";
import { PROMPT_HISTORY_LIST_ID } from "./PromptHistoryPicker";

/**
 * The composer row's history control, beside the attach button:
 * opens the searchable list of earlier prompts (Ctrl/Cmd+K does the same).
 */
interface Props {
  open: boolean;
  disabled?: boolean;
  onToggle: () => void;
}

export default function PromptHistoryButton({ open, disabled = false, onToggle }: Props) {
  return (
    <button
      type="button"
      data-testid="prompt-history-open"
      onMouseDown={(e) => {
        // Keep focus where it is: with the list open, a mouse down on this button must not
        // blur the search field (which would close the list before the click reopens it).
        e.preventDefault();
      }}
      onClick={onToggle}
      disabled={disabled}
      aria-label={PROMPT_HISTORY_BUTTON_LABEL}
      title={`${PROMPT_HISTORY_BUTTON_LABEL} (Ctrl+K)`}
      aria-haspopup="listbox"
      aria-expanded={open}
      aria-controls={open ? PROMPT_HISTORY_LIST_ID : undefined}
      aria-keyshortcuts="Control+K Meta+K"
      style={{
        width: 36,
        height: 36,
        flexShrink: 0,
        border: "1px solid var(--color-border-dark)",
        background: open
          ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
          : "transparent",
        color: "var(--color-text-primary)",
        cursor: disabled ? "default" : "pointer",
        opacity: disabled ? 0.5 : 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexDirection: "column",
      }}
    >
      <History size={16} strokeWidth={2} aria-hidden="true" />
    </button>
  );
}
