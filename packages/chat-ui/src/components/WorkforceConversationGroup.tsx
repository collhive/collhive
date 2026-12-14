import type { ConversationGroup, EmployeePersona } from "@collhive/types";
import type { ConversationGroupsView } from "../conversationGroupsView";
import ConversationGroupList from "./ConversationGroupList";
import PersonaAvatar from "./PersonaAvatar";

/**
 * A combined ("Analyst & Planner") or "Other conversations" group in the
 * Workforce sidebar (decision 2026-10-20) — a row that expands
 * (a toggle like the persona cards; any number may be open) into the group's recent
 * conversations. No Skills or Automations sub-lists: a group of several
 * personas, or of none, has neither. "Other conversations" holds legacy
 * conversations with no selection and ones whose personas can no longer be
 * reached; opening one offers the persona re-pick in the chat column.
 */
interface Props {
  group: ConversationGroup;
  /** The caller's personas (picker order) — the group's avatars come from these. */
  personas: EmployeePersona[];
  expanded: boolean;
  onExpand: () => void;
  onCollapse: () => void;
  view: ConversationGroupsView;
}

export default function WorkforceConversationGroup({
  group,
  personas,
  expanded,
  onExpand,
  onCollapse,
  view,
}: Props) {
  const members = group.persona_ids
    .map((id) => personas.find((p) => p.id === id))
    .filter((p): p is EmployeePersona => p !== undefined);
  const shownPersonas = members.slice(0, 2);
  const hiddenCount = members.length - shownPersonas.length;
  const subtitle = `${group.total} ${group.total === 1 ? "conversation" : "conversations"}`;
  const header = (
    <>
      {group.kind === "other" ? (
        <span
          aria-hidden="true"
          style={{
            width: 22,
            height: 22,
            border: "1px dashed var(--color-text-secondary)",
            flexShrink: 0,
          }}
        />
      ) : (
        <span
          role="img"
          aria-label={group.name}
          style={{ display: "flex", alignItems: "center", flexShrink: 0 }}
        >
          {shownPersonas.map((p, i) => (
            <span key={p.id} style={{ marginLeft: i === 0 ? 0 : -8, display: "flex" }}>
              <PersonaAvatar name={p.name} iconUrl={p.icon_url} />
            </span>
          ))}
          {hiddenCount > 0 && (
            <span style={{ marginLeft: 4, fontSize: 10, color: "var(--color-text-secondary)" }}>
              +{hiddenCount}
            </span>
          )}
        </span>
      )}
      <div style={{ minWidth: 0, flex: 1 }}>
        <div
          style={{
            fontSize: 12.5,
            fontWeight: 500,
            color: expanded ? "var(--color-accent-text)" : "var(--color-text-primary)",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {group.name}
        </div>
        <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 2 }}>
          {subtitle}
        </div>
      </div>
    </>
  );

  if (!expanded) {
    return (
      <button
        type="button"
        onClick={onExpand}
        aria-label={`Expand group ${group.name}`}
        aria-expanded={false}
        data-workforce-toggle={group.key}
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
        {header}
      </button>
    );
  }

  return (
    <div
      style={{
        background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
        borderLeft: "2px solid var(--color-warm-authority)",
        padding: "8px 8px 12px",
        marginBottom: 4,
      }}
    >
      <button
        type="button"
        onClick={onCollapse}
        aria-label={`Collapse group ${group.name}`}
        aria-expanded={true}
        data-workforce-toggle={group.key}
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          width: "100%",
          padding: 0,
          background: "none",
          border: "none",
          cursor: "pointer",
          textAlign: "left",
          fontFamily: "inherit",
        }}
      >
        {header}
      </button>
      <ConversationGroupList group={group} view={view} />
    </div>
  );
}
