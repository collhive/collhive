import type { UsePersonaRepickResult } from "@collhive/chat-core";
import type { EmployeePersona } from "@collhive/types";
import PersonaSelector from "./PersonaSelector";

interface Props {
  /** The caller's connected personas (`GET /api/personas`) — the only ones the server accepts. */
  personas: EmployeePersona[];
  repick: UsePersonaRepickResult;
  appDisplayName: string;
}

/**
 * The in-conversation persona re-pick, opened from the
 * composer's "Pick a persona" affordance on a conversation with no persona
 * the caller can still reach. Reuses `PersonaSelector` (the same cards the
 * start screen shows, over the same connected-persona list) with its own
 * heading, plus Continue/Cancel. The conversation's old turns stay above
 * it untouched; Continue sends the pick and the screen re-reads the
 * conversation, which re-enables the composer.
 */
export default function PersonaRepickPanel({ personas, repick, appDisplayName }: Props) {
  const canContinue = repick.selectedIds.length > 0 && !repick.submitting;
  return (
    <div
      data-testid="persona-repick-panel"
      style={{
        padding: "12px 12px 4px",
        display: "flex",
        flexDirection: "column",
        gap: 10,
      }}
    >
      <PersonaSelector
        personas={personas}
        selectedIds={repick.selectedIds}
        onToggle={repick.toggle}
        appDisplayName={appDisplayName}
        title="Pick a persona"
        subtitle="Choose who to continue this conversation with."
      />
      {repick.error && (
        <p
          role="alert"
          data-testid="persona-repick-error"
          style={{ margin: 0, fontSize: 12, color: "var(--color-error)", textAlign: "center" }}
        >
          {repick.error}
        </p>
      )}
      <div style={{ display: "flex", justifyContent: "center", gap: 8 }}>
        <button
          type="button"
          onClick={repick.cancel}
          disabled={repick.submitting}
          style={{
            border: "1px solid var(--color-border-dark)",
            background: "none",
            color: "var(--color-text-secondary)",
            padding: "6px 14px",
            fontSize: 12,
            cursor: repick.submitting ? "default" : "pointer",
            fontFamily: "inherit",
          }}
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={() => void repick.submit()}
          disabled={!canContinue}
          style={{
            border: "none",
            background: canContinue
              ? "var(--color-warm-authority)"
              : "color-mix(in srgb, var(--color-text-primary) 8%, transparent)",
            color: canContinue ? "var(--color-on-accent)" : "var(--color-text-secondary)",
            padding: "6px 14px",
            fontSize: 12,
            fontWeight: 600,
            cursor: canContinue ? "pointer" : "default",
            fontFamily: "inherit",
          }}
        >
          {repick.submitting ? "Saving…" : "Continue"}
        </button>
      </div>
    </div>
  );
}
