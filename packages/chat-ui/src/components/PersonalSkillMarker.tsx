/**
 * The "only you" marker on a personal skill —
 * shown in muted text after the skill's name on a persona card's Skills
 * list and on the `/` picker's rows. Identity information, not an
 * affordance, so never hover-gated.
 */
import { PERSONAL_SKILL_LABEL, PERSONAL_SKILL_MARKER_WORDS } from "@collhive/chat-core";
import { Lock } from "lucide-react";

/** The icon-only variant's tooltip and label. */
const PERSONAL_SKILL_ICON_LABEL = "Only you";

export default function PersonalSkillMarker({
  iconOnly = false,
  id,
}: {
  iconOnly?: boolean;
  id?: string;
}) {
  return (
    <span
      id={id}
      role="img"
      aria-label={iconOnly ? PERSONAL_SKILL_ICON_LABEL : PERSONAL_SKILL_LABEL}
      title={iconOnly ? PERSONAL_SKILL_ICON_LABEL : PERSONAL_SKILL_LABEL}
      data-testid="personal-skill-marker"
      style={{
        fontSize: 9.5,
        fontFamily: "var(--font-mono)",
        letterSpacing: "0.04em",
        color: "var(--color-text-secondary)",
        flexShrink: 0,
        display: "inline-flex",
        alignItems: "center",
        gap: 3,
      }}
    >
      <Lock size={10} strokeWidth={1.8} aria-hidden="true" />
      {!iconOnly && PERSONAL_SKILL_MARKER_WORDS}
    </span>
  );
}
