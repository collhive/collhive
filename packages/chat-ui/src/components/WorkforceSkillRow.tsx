import type { EmployeeSkill } from "@collhive/chat-core";
import { Pencil } from "lucide-react";
import { useId, useState } from "react";
import PersonalSkillMarker from "./PersonalSkillMarker";

/**
 * One row in a persona's Skills sub-list (Workforce sidebar). A plain row and, when the admin set
 * one, a second line naming what the skill expects from the caller - shown
 * unconditionally, since it is useful for deciding whether to load the
 * skill in the first place.
 *
 * The WHOLE row is one `<button>` that loads the skill. Its
 * name and `title` say what happens: `Use skill <name> in this
 * conversation` when the open conversation already includes the card's
 * persona (`loadsInPlace`), else `Start a new chat with skill <name>`.
 * A `skill.personal` row shows `PersonalSkillMarker` as the
 * lock icon alone ("Only you") and, when `onEdit` is supplied (only ever
 * for the caller's own personal skill), an always-visible muted pencil
 * icon button that opens the teach-a-skill page prefilled. The pencil is a
 * SIBLING of the row button: a button inside a button is invalid HTML.
 *
 * A `skill.restricted` row renders a
 * "limited" marker — some of the skill's tools are not offered to the
 * caller, either because their security profile denies them (left out of
 * `skill.tools`) or because their own credential for a per-user server
 * cannot see them (kept in `skill.tools`). The tooltip names no cause.
 * A skill whose every tool is unavailable is still listed, limited, and
 * still runs — tool-less, from its instructions.
 */
interface Props {
  skill: EmployeeSkill;
  /** The open conversation includes this card's persona: the click loads in place. */
  loadsInPlace?: boolean;
  onLoad: () => void;
  onEdit?: () => void;
}

export default function WorkforceSkillRow({ skill, loadsInPlace = false, onLoad, onEdit }: Props) {
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const revealed = hovered || focused;
  const uid = useId();
  const describedBy =
    [
      skill.personal ? `${uid}-personal` : null,
      skill.restricted ? `${uid}-limited` : null,
      skill.expects ? `${uid}-expects` : null,
    ]
      .filter(Boolean)
      .join(" ") || undefined;
  const loadLabel = loadsInPlace
    ? `Use skill ${skill.display_name} in this conversation`
    : `Start a new chat with skill ${skill.display_name}`;

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: mouse enter/leave only tracks hover state for the row's visual highlight — the interactive elements are the buttons inside, independently reachable by keyboard.
    <div
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: 4,
        padding: 4,
        background: revealed
          ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
          : "transparent",
        border: revealed ? "1px solid var(--color-border-accent)" : "1px solid transparent",
      }}
    >
      <button
        type="button"
        onClick={onLoad}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        aria-label={loadLabel}
        title={loadLabel}
        aria-describedby={describedBy}
        style={{
          flex: 1,
          minWidth: 0,
          background: "none",
          border: "none",
          padding: 0,
          cursor: "pointer",
          textAlign: "left",
          font: "inherit",
          color: "inherit",
        }}
      >
        <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span
            style={{
              flex: 1,
              fontSize: 11.5,
              color: "var(--color-text-primary)",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {skill.display_name}
          </span>
          {skill.personal && <PersonalSkillMarker iconOnly id={`${uid}-personal`} />}
          {skill.restricted && (
            <span
              id={`${uid}-limited`}
              title="Some of this skill's tools are not available to you."
              style={{
                fontSize: 9.5,
                fontFamily: "var(--font-mono)",
                letterSpacing: "0.04em",
                color: "var(--color-text-secondary)",
                flexShrink: 0,
              }}
            >
              limited
            </span>
          )}
        </span>
        {skill.expects && (
          <span
            id={`${uid}-expects`}
            style={{
              display: "block",
              marginTop: 2,
              fontSize: 9.5,
              fontFamily: "var(--font-mono)",
              color: "var(--color-text-secondary)",
            }}
          >
            expects · {skill.expects}
          </span>
        )}
      </button>
      {onEdit && (
        <button
          type="button"
          onClick={onEdit}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          aria-label={`Edit skill ${skill.display_name}`}
          title={`Edit skill ${skill.display_name}`}
          data-testid="skill-edit"
          style={{
            background: "none",
            border: "none",
            padding: 0,
            cursor: "pointer",
            color: "var(--color-text-secondary)",
            display: "inline-flex",
            alignItems: "center",
            flexShrink: 0,
          }}
        >
          <Pencil size={11} strokeWidth={1.8} aria-hidden="true" />
        </button>
      )}
    </div>
  );
}
