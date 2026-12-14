import type { InvocableSkill } from "@collhive/chat-core";
import SkillPickerRow from "./SkillPickerRow";

/**
 * The composer's `/` skill picker:
 * typing `/` lists the skills the conversation's selected personas offer,
 * filtered by what follows the slash. ArrowUp/ArrowDown move, Enter picks,
 * Escape closes (the keys are handled by the composer, which owns focus).
 * Picking attaches the skill to the next message as a chip.
 */
interface Props {
  rows: InvocableSkill[];
  activeIndex: number;
  onPick: (row: InvocableSkill) => void;
  onHover: (index: number) => void;
}

export const SKILL_PICKER_ID = "skill-picker";

export default function SkillPicker({ rows, activeIndex, onPick, onHover }: Props) {
  return (
    <div
      id={SKILL_PICKER_ID}
      role="listbox"
      aria-label="Skills you can invoke"
      data-testid="skill-picker"
      style={{
        margin: "8px 12px 0",
        border: "1px solid var(--color-border-dark)",
        background: "var(--color-surface-elevated)",
        boxShadow: "0 8px 24px rgba(0,0,0,0.35)",
        maxHeight: 220,
        overflowY: "auto",
      }}
    >
      {rows.length === 0 ? (
        <div style={{ padding: "8px 12px", fontSize: 11, color: "var(--color-text-secondary)" }}>
          No skill to invoke here.
        </div>
      ) : (
        rows.map((row, index) => (
          <SkillPickerRow
            key={row.skill.id}
            id={`${SKILL_PICKER_ID}-${index}`}
            row={row}
            active={index === activeIndex}
            separated={index > 0}
            onPick={() => onPick(row)}
            onHover={() => onHover(index)}
          />
        ))
      )}
    </div>
  );
}
