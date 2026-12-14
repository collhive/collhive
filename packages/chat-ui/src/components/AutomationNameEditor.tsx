import { AUTOMATION_NAME_MAX_LENGTH, normalizeAutomationName } from "@collhive/chat-core";
import { Check, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { apiErrorMessage } from "../apiError";

interface Props {
  /** The name shown now. */
  initialName: string;
  /** Persist the trimmed name; rejects when the server refuses (duplicate, too long, transport). */
  onSave: (name: string) => Promise<void>;
  onCancel: () => void;
  /** Text size in px, so the field matches the heading it replaces. */
  fontSize?: number;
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

const SAVE_FAILED = "Couldn't rename. Check your connection and try again.";

/**
 * The inline rename field of an automation, following the
 * conversation rename's conventions: Enter saves, Esc cancels, a
 * blur saves when the text changed and cancels when it did not, the text is
 * trimmed, Save is disabled while it is empty and the field stops at the
 * server's limit. A refused save keeps the field open and says why (a name
 * another automation already has, a name that is too long, a transport error).
 */
export default function AutomationNameEditor({
  initialName,
  onSave,
  onCancel,
  fontSize = 14,
}: Props) {
  const [draft, setDraft] = useState(initialName);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rootRef = useRef<HTMLFieldSetElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);

  const normalized = normalizeAutomationName(draft);
  const unchanged = normalized === null || normalized === initialName.trim();
  const empty = normalized === null;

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
    } catch (e) {
      setError(apiErrorMessage(e, SAVE_FAILED));
      setBusy(false);
    }
  }

  return (
    <fieldset
      ref={rootRef}
      aria-label="Rename automation"
      style={{ flex: 1, minWidth: 0, padding: 0, margin: 0, border: "none" }}
      onBlur={(e) => {
        // Focus moving to the Save/Cancel buttons is still "inside".
        if (busy || error !== null || rootRef.current?.contains(e.relatedTarget as Node | null)) {
          return;
        }
        if (unchanged) onCancel();
        else void submit();
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
        <input
          ref={inputRef}
          type="text"
          value={draft}
          maxLength={AUTOMATION_NAME_MAX_LENGTH}
          placeholder="Automation name"
          aria-label="Automation name"
          aria-invalid={error !== null || empty}
          readOnly={busy}
          onChange={(e) => {
            setDraft(e.target.value);
            setError(null);
          }}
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
            fontSize,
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
          disabled={empty || busy}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => void submit()}
          style={{
            ...ICON_BUTTON_STYLE,
            color: "var(--color-accent-text)",
            opacity: empty || busy ? 0.4 : 1,
            cursor: empty || busy ? "default" : "pointer",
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
      {(error !== null || empty) && (
        <div role="alert" style={{ fontSize: 11, color: "var(--color-error)", marginTop: 3 }}>
          {error ?? "A name can't be empty."}
        </div>
      )}
    </fieldset>
  );
}
