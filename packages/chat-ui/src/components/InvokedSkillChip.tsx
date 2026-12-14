import type { InvokedSkill } from "@collhive/chat-core";
import { X } from "lucide-react";

/**
 * The composer chip for an explicitly invoked skill: the next message runs that skill under `personaName`, for
 * that ONE turn — the chip clears when the message is sent. `×` removes it
 * without sending.
 */
interface Props {
  skill: InvokedSkill;
  onClear: () => void;
}

export default function InvokedSkillChip({ skill, onClear }: Props) {
  return (
    <div
      data-testid="invoked-skill-chip"
      style={{ display: "flex", alignItems: "center", gap: 8, padding: "8px 12px 0" }}
    >
      <span
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 8,
          height: 24,
          padding: "0 8px",
          border: "1px solid var(--color-border-accent)",
          color: "var(--color-accent-text)",
          fontSize: 11,
        }}
      >
        <span aria-hidden="true">/</span>
        <span>{skill.displayName}</span>
        <span style={{ color: "var(--color-text-secondary)" }}>· {skill.personaName}</span>
        <button
          type="button"
          onClick={onClear}
          aria-label={`Remove skill ${skill.displayName}`}
          style={{
            background: "none",
            border: "none",
            color: "var(--color-text-secondary)",
            cursor: "pointer",
            fontSize: 12,
            lineHeight: 1,
            padding: 0,
          }}
        >
          <X size={12} aria-hidden="true" />
        </button>
      </span>
    </div>
  );
}
