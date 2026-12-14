import type { EmployeePersona } from "@collhive/types";
import { Check } from "lucide-react";
import PersonaAvatar from "./PersonaAvatar";

/**
 * "Start a conversation — choose who to talk to" (the start-state grid). Only the picker: one card
 * per persona the caller is connected to, multi-selectable. Everything
 * else on this screen (the Workforce/Deliveries left rail) is
 * not built here.
 *
 * There is no "Automatic" card any more — every
 * conversation runs under at least one of the caller's connected personas,
 * and the Supervisor routes each message among the selected personas'
 * skills. Exactly one persona is pre-selected by the caller
 * (`defaultPersonaSelection`); zero personas renders an empty state instead
 * of a grid (the composer is disabled in that case, see ChatScreen.tsx).
 */

/** Shown instead of the grid when the caller is connected to no persona. */
export const NO_PERSONAS_MESSAGE =
  "You're not connected to any persona yet. Ask your administrator to connect you.";

interface Props {
  personas: EmployeePersona[];
  selectedIds: string[];
  onToggle: (personaId: string) => void;
  appDisplayName: string;
  /** Tenant-configured greeting (System Config), shown above the picker when set — this
   * predates persona selection and is preserved, not part of the original start-state design. */
  welcomeMessage?: string | null;
  /** Heading override — the in-conversation re-pick reuses this picker. */
  title?: string;
  /** Sub-heading override (see `title`). */
  subtitle?: string;
}

export default function PersonaSelector({
  personas,
  selectedIds,
  onToggle,
  appDisplayName,
  welcomeMessage,
  title = "Start a conversation",
  subtitle = "Choose who to talk to.",
}: Props) {
  return (
    <div
      data-testid="persona-selector"
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        textAlign: "center",
        maxWidth: 640,
        margin: "0 auto",
      }}
    >
      <div
        style={{
          fontSize: 22,
          fontWeight: 600,
          letterSpacing: "-0.01em",
          color: "var(--color-text-primary)",
        }}
      >
        {title}
      </div>
      <div style={{ marginTop: 8, fontSize: 13, color: "var(--color-text-secondary)" }}>
        {subtitle}
      </div>
      {welcomeMessage && (
        <div style={{ marginTop: 4, fontSize: 12, color: "var(--color-text-secondary)" }}>
          {welcomeMessage}
        </div>
      )}

      {personas.length === 0 ? (
        <div
          data-testid="persona-selector-empty"
          style={{
            marginTop: 24,
            fontSize: 13,
            lineHeight: 1.6,
            color: "var(--color-text-secondary)",
          }}
        >
          {NO_PERSONAS_MESSAGE}
        </div>
      ) : (
        <>
          <div
            style={{
              marginTop: 24,
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(140px, 1fr))",
              gap: 12,
              width: "100%",
            }}
          >
            {/* One card per accessible persona */}
            {personas.map((persona) => {
              const selected = selectedIds.includes(persona.id);
              return (
                <button
                  key={persona.id}
                  type="button"
                  onClick={() => onToggle(persona.id)}
                  aria-pressed={selected}
                  style={{
                    position: "relative",
                    border: selected
                      ? "1px solid var(--color-warm-authority)"
                      : "1px solid var(--color-border-dark)",
                    padding: 16,
                    background: selected
                      ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
                      : "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
                    textAlign: "left",
                    cursor: "pointer",
                    fontFamily: "inherit",
                  }}
                >
                  {selected && (
                    <span
                      style={{
                        position: "absolute",
                        top: 12,
                        right: 12,
                        width: 16,
                        height: 16,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        fontSize: 10,
                        background: "var(--color-warm-authority)",
                        color: "var(--color-on-accent)",
                      }}
                    >
                      <Check size={10} strokeWidth={2.5} aria-hidden="true" />
                    </span>
                  )}
                  <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} />
                  <div
                    style={{
                      marginTop: 12,
                      fontSize: 13,
                      fontWeight: 500,
                      color: "var(--color-text-primary)",
                    }}
                  >
                    {persona.name}
                  </div>
                  <div style={{ marginTop: 4, fontSize: 11, color: "var(--color-text-secondary)" }}>
                    {`${persona.skill_count} ${persona.skill_count === 1 ? "skill" : "skills"}`}
                  </div>
                </button>
              );
            })}
          </div>

          <div
            style={{
              marginTop: 24,
              fontSize: 11.5,
              lineHeight: 1.6,
              color: "var(--color-text-secondary)",
            }}
          >
            Pick one or several — {appDisplayName} routes each message to the right skill among the
            personas you pick.
          </div>
        </>
      )}
    </div>
  );
}
