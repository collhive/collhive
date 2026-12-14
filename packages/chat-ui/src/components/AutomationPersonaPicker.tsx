import type { EmployeePersona } from "@collhive/types";
import { chatButtonStyle } from "../chatControlStyles";

interface Props {
  /** The caller's connected, usable personas — what `GET /api/personas` returns. */
  personas: EmployeePersona[];
  loading?: boolean;
  onPick: (persona: EmployeePersona) => void;
  onCancel: () => void;
}

/**
 * The persona step of the Automations screen's own create action: an automation belongs to ONE persona, fixed for good —
 * there is no change-persona action anywhere — so the screen asks which
 * FIRST. (A "+ New automation" on a persona's Workforce card already knows
 * and skips this.) Only connected, usable personas are offered.
 */
export default function AutomationPersonaPicker({
  personas,
  loading = false,
  onPick,
  onCancel,
}: Props) {
  return (
    <div
      data-testid="automation-persona-picker"
      style={{ display: "flex", flexDirection: "column", gap: 12, maxWidth: 360 }}
    >
      <span
        style={{
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: "0.06em",
          color: "var(--color-text-secondary)",
          textTransform: "uppercase",
        }}
      >
        Which persona runs it?
      </span>
      <span
        style={{
          fontSize: 12,
          lineHeight: 1.5,
          color: "var(--color-text-secondary)",
        }}
      >
        Every step runs as this persona, and it can't be changed later.
      </span>
      {loading ? (
        <span style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>Loading…</span>
      ) : personas.length === 0 ? (
        <span style={{ fontSize: 12, color: "var(--color-text-secondary)" }} role="alert">
          You aren't connected to any persona yet — ask your administrator to connect you to one.
        </span>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          {personas.map((persona) => (
            <button
              key={persona.id}
              type="button"
              onClick={() => onPick(persona)}
              style={{
                textAlign: "left",
                padding: "9px 12px",
                border: "1px solid var(--color-border-dark)",
                background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
                cursor: "pointer",
                fontFamily: "inherit",
                display: "flex",
                flexDirection: "column",
                gap: 3,
              }}
            >
              <span style={{ fontSize: 12.5, fontWeight: 500, color: "var(--color-text-primary)" }}>
                {persona.name}
              </span>
              {persona.description && (
                <span
                  style={{
                    fontSize: 11,
                    fontFamily: "var(--font-mono)",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  {persona.description}
                </span>
              )}
            </button>
          ))}
        </div>
      )}
      <div>
        <button type="button" onClick={onCancel} style={chatButtonStyle("ghost", { small: true })}>
          Cancel
        </button>
      </div>
    </div>
  );
}
