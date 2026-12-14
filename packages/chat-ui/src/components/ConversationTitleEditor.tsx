import { CONVERSATION_TITLE_MAX_LENGTH, normalizeConversationTitle } from "@collhive/chat-core";
import { Check, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

interface Props {
  /** The title the row shows now (empty for an untitled conversation). */
  initialTitle: string;
  /** Persist the trimmed title; rejects if the server refuses. */
  onSave: (title: string) => Promise<void>;
  onCancel: () => void;
}

const ICON_BUTTON_STYLE = {
  background: "none",
  border: "none",
  cursor: "pointer",
  padding: 2,
  display: "flex",
  alignItems: "center",
  color: "var(--color-text-secondary)",
} as const;

/**
 * The inline rename field of a sidebar conversation row. Enter
 * saves, Esc cancels, and a blur saves if the text changed and cancels if it
 * did not. Save is disabled while the text is empty or whitespace; a refused
 * save keeps the field open with a short inline error.
 */
export default function ConversationTitleEditor({ initialTitle, onSave, onCancel }: Props) {
  const [draft, setDraft] = useState(initialTitle);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rootRef = useRef<HTMLFieldSetElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);

  const normalized = normalizeConversationTitle(draft);
  const unchanged = normalized === null || normalized === initialTitle.trim();

  async function submit() {
    if (busy || normalized === null) return;
    if (unchanged) {
      onCancel();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onSave(normalized);
    } catch {
      setError("Couldn't rename. Try again.");
      setBusy(false);
    }
  }

  return (
    <fieldset
      ref={rootRef}
      aria-label="Rename title"
      style={{ flex: 1, minWidth: 0, padding: "6px 8px", margin: 0, border: "none" }}
      onBlur={(e) => {
        // Focus moving to the Save/Cancel buttons is still "inside".
        if (busy || rootRef.current?.contains(e.relatedTarget as Node | null)) return;
        if (unchanged) onCancel();
        else void submit();
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
        <input
          ref={inputRef}
          type="text"
          value={draft}
          maxLength={CONVERSATION_TITLE_MAX_LENGTH}
          placeholder="Conversation title"
          aria-label="Conversation title"
          aria-invalid={error !== null}
          readOnly={busy}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            e.stopPropagation();
            if (e.key === "Enter") {
              e.preventDefault();
              void submit();
            } else if (e.key === "Escape") {
              e.preventDefault();
              onCancel();
            }
          }}
          style={{
            flex: 1,
            minWidth: 0,
            fontSize: 12.5,
            padding: "3px 6px",
            borderRadius: 0,
            border: "1px solid var(--color-border-accent)",
            background: "var(--color-surface)",
            color: "var(--color-text-primary)",
          }}
        />
        <button
          type="button"
          aria-label="Save name"
          disabled={normalized === null || busy}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => void submit()}
          style={{
            ...ICON_BUTTON_STYLE,
            color: "var(--color-accent-text)",
            opacity: normalized === null || busy ? 0.4 : 1,
            cursor: normalized === null || busy ? "default" : "pointer",
          }}
        >
          <Check size={14} strokeWidth={1.8} aria-hidden="true" />
        </button>
        <button
          type="button"
          aria-label="Cancel rename"
          disabled={busy}
          onMouseDown={(e) => e.preventDefault()}
          onClick={onCancel}
          style={ICON_BUTTON_STYLE}
        >
          <X size={14} strokeWidth={1.8} aria-hidden="true" />
        </button>
      </div>
      {error !== null && (
        <div role="alert" style={{ fontSize: 11, color: "var(--color-error)", marginTop: 3 }}>
          {error}
        </div>
      )}
    </fieldset>
  );
}
