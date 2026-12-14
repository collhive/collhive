import { useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";

interface Props {
  onCreate: (name: string) => void;
  onCancel: () => void;
  creating?: boolean;
  error?: string | null;
}

/** Falls back name for a blank submit. */
export const DEFAULT_STARTER_AUTOMATION_NAME = "Untitled automation";

const labelStyle: React.CSSProperties = {
  fontSize: 11,
  fontWeight: 600,
  letterSpacing: "0.06em",
  color: "var(--color-text-secondary)",
  display: "block",
  textTransform: "uppercase",
};

/**
 * The "+ New" name prompt ("'New' creates a minimal
 * automation and opens the composer directly"). Replaces the old
 * `NewAutomationForm` wizard: this asks for a name ONLY, and the caller
 * (`AutomationsScreen`) turns that into a starter automation via the
 * existing compose API (seeded scheduled trigger + ai_step + chat
 * delivery) and immediately opens it in the composer, where every param/
 * trigger/wiring choice the old wizard collected up front now gets made
 * instead.
 *
 * A blank name (or one that's only whitespace) falls back to
 * `DEFAULT_STARTER_AUTOMATION_NAME` — enforced by the CALLER, not this
 * component: `submit()` always passes `onCreate` the trimmed value as-is,
 * so `onCreate` CAN receive `""` (a blank/whitespace-only submit); the
 * caller (`AutomationsScreen.handleCreateStarter`) is what applies the
 * fallback (`rawName.trim() || DEFAULT_STARTER_AUTOMATION_NAME`). Enter and
 * the Create button both go through this same `submit()`, so both trigger
 * the identical fallback in the caller.
 */
export default function AutomationNamePrompt({
  onCreate,
  onCancel,
  creating = false,
  error = null,
}: Props) {
  const [name, setName] = useState("");

  function submit() {
    if (creating) return;
    onCreate(name.trim());
  }

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 12,
        padding: 16,
        background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
        border: "1px solid var(--color-border-accent)",
      }}
    >
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <label htmlFor="automation-name-prompt" style={labelStyle}>
          Name
        </label>
        <input
          id="automation-name-prompt"
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") submit();
          }}
          placeholder={DEFAULT_STARTER_AUTOMATION_NAME}
          disabled={creating}
          // biome-ignore lint/a11y/noAutofocus: an intentional prompt with exactly one field.
          autoFocus
          className="chat-field"
          style={{ width: "100%" }}
        />
        <div
          style={{
            fontSize: 11,
            color: "var(--color-text-secondary)",
            fontFamily: "var(--font-mono)",
            lineHeight: 1.5,
          }}
        >
          Starts with a daily schedule, an AI step, and chat delivery — reshape it in the composer.
        </div>
      </div>

      {error && (
        <div
          style={{
            fontSize: 11,
            color: "var(--color-error)",
            fontFamily: "var(--font-mono)",
          }}
        >
          {error}
        </div>
      )}

      <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
        <button
          type="button"
          onClick={onCancel}
          disabled={creating}
          style={chatButtonStyle("ghost", { small: true, disabled: creating })}
        >
          Cancel
        </button>
        <button
          type="button"
          disabled={creating}
          onClick={submit}
          style={chatButtonStyle("primary", { small: true, disabled: creating })}
        >
          {creating ? "Creating…" : "Create"}
        </button>
      </div>
    </div>
  );
}
