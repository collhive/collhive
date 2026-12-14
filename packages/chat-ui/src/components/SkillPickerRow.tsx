import { extraToolsLabel, type InvocableSkill } from "@collhive/chat-core";
import PersonalSkillMarker from "./PersonalSkillMarker";

/** One row of the composer's `/` skill picker. */
interface Props {
  row: InvocableSkill;
  id: string;
  active: boolean;
  onPick: () => void;
  onHover: () => void;
  /** A hairline above the row (every row but the first). */
  separated?: boolean;
}

export default function SkillPickerRow({
  row,
  id,
  active,
  onPick,
  onHover,
  separated = false,
}: Props) {
  const extra = extraToolsLabel(row.extraToolCount);
  return (
    <div
      id={id}
      role="option"
      aria-selected={active}
      tabIndex={-1}
      data-testid="skill-picker-row"
      onMouseDown={(e) => {
        // Keep focus in the composer — the pick happens on mouse down.
        e.preventDefault();
        onPick();
      }}
      onMouseEnter={onHover}
      style={{
        padding: "8px 12px 8px 10px",
        cursor: "pointer",
        background: active
          ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
          : "transparent",
        borderTop: separated ? "1px solid var(--color-border-dark)" : "none",
        borderLeft: active ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
      }}
    >
      <div style={{ display: "flex", gap: 8, alignItems: "baseline", fontSize: 12.5 }}>
        <span style={{ color: "var(--color-text-primary)" }}>{row.skill.display_name}</span>
        {row.skill.personal && <PersonalSkillMarker />}
        <span style={{ color: "var(--color-text-secondary)", fontSize: 11 }}>
          · {row.persona.name}
        </span>
        {extra && (
          <span style={{ color: "var(--color-accent-text)", fontSize: 10 }}>· {extra}</span>
        )}
        {row.skill.restricted && (
          <span
            style={{
              // --color-attention on the active row's gold wash is 4.28:1 in light.
              color: active ? "var(--color-text-primary)" : "var(--color-attention)",
              fontSize: 10,
            }}
          >
            · restricted
          </span>
        )}
      </div>
      {row.skill.description && (
        <div style={{ color: "var(--color-text-secondary)", fontSize: 11, marginTop: 2 }}>
          {row.skill.description}
        </div>
      )}
    </div>
  );
}
