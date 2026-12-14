import type { ConversationActivity, EmployeePersona } from "@collhive/types";
import { useId } from "react";
import { formatWorkforceSubtitle } from "../workforceSubtitle";
import ConversationActivityDot from "./ConversationActivityDot";
import PersonaAvatar from "./PersonaAvatar";

/**
 * A collapsed persona row in the Workforce sidebar (the skill count and the `· N automations` fragment).
 * The dot at the right (formerly an
 * always-green "Reachable" square, which carried no information since `GET
 * /api/personas` lists only reachable + enabled personas) is the aggregate of
 * the persona's loaded conversation dots - the most urgent state, with how
 * many conversations are in it - and absent when none has an activity. It is
 * an image with a text label; the button keeps its own name and points at
 * the label with `aria-describedby` (a button's children are presentational).
 *
 * `aria-label="Expand persona <name>"` (`PersonaSelector`'s "Start a conversation" picker renders its own
 * button carrying the same bare persona name, so an accessible name of
 * just `persona.name` would be ambiguous between the two.
 */
interface Props {
  persona: EmployeePersona;
  skillCount: number;
  /** The persona's aggregate conversation activity; null when none has one. */
  aggregate: { activity: ConversationActivity; count: number } | null;
  onExpand: () => void;
}

export default function WorkforcePersonaRow({ persona, skillCount, aggregate, onExpand }: Props) {
  const dotId = useId();
  return (
    <button
      type="button"
      onClick={onExpand}
      aria-label={`Expand persona ${persona.name}`}
      aria-expanded={false}
      aria-describedby={aggregate ? dotId : undefined}
      data-workforce-toggle={persona.id}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        padding: 8,
        background: "none",
        border: "none",
        borderLeft: "2px solid transparent",
        cursor: "pointer",
        textAlign: "left",
        fontFamily: "inherit",
      }}
    >
      <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} />
      <div style={{ minWidth: 0, flex: 1 }}>
        <div
          style={{
            fontSize: 12.5,
            fontWeight: 500,
            color: "var(--color-text-primary)",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {persona.name}
        </div>
        <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 2 }}>
          {formatWorkforceSubtitle(skillCount, (persona.automations ?? []).length)}
        </div>
      </div>
      {aggregate && (
        <ConversationActivityDot id={dotId} activity={aggregate.activity} count={aggregate.count} />
      )}
    </button>
  );
}
