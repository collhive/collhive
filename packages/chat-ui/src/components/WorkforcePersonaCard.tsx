import type { createClient } from "@collhive/api-client";
import type { EmployeeSkill } from "@collhive/chat-core";
import { aggregateActivity } from "@collhive/chat-core";
import type { EmployeePersona, EmployeePersonaAutomation } from "@collhive/types";
import { useId } from "react";
import { type ConversationGroupsView, personaGroupKey } from "../conversationGroupsView";
import { usePersonaCardSection } from "../hooks/usePersonaCardSection";
import { formatWorkforceSubtitle } from "../workforceSubtitle";
import ConversationActivityDot from "./ConversationActivityDot";
import PersonaAvatar from "./PersonaAvatar";
import WorkforceAutomationsSection from "./WorkforceAutomationsSection";
import WorkforceCollapsibleSection from "./WorkforceCollapsibleSection";
import WorkforceRecentConversations from "./WorkforceRecentConversations";
import WorkforceSkillRow from "./WorkforceSkillRow";
import WorkforceToolsSection from "./WorkforceToolsSection";

/**
 * The expanded persona card in the Workforce sidebar
 * (four toggles) - the header
 * (avatar, name, subtitle, the persona's aggregate activity dot; a click
 * collapses the card back to its row), then, top to bottom:
 *
 *   1. Recent conversations - this persona's conversations (automation result
 *      threads excluded), with a + that starts a new chat with it alone;
 *   2. Automations - one block per automation with its result threads, and a +
 *      for a new automation (`WorkforceAutomationsSection`);
 *   3. Skills - every skill, the caller's own first, with a + that teaches a
 *      new one (the former "+ Teach a skill"; "+ New automation" left);
 *   4. Tools - DEBUG only, the persona's attached servers and
 *      their tools. Last DELIBERATELY (reversing).
 *
 * Every section is a collapsible toggle remembered per persona
 * (`personaCardSections`); each + is a separate, always-visible button.
 */
interface Props {
  persona: EmployeePersona;
  skills: EmployeeSkill[];
  /** True while `GET /api/skills` is still in flight — shows a neutral
   * "Loading…" instead of "No skills yet.": the
   * latter is misleading while the fetch just hasn't settled yet, since
   * `skills` starts empty regardless of whether the persona truly has
   * none. */
  skillsLoading: boolean;
  /** The open conversation includes this persona, so a skill click loads in place. */
  loadsInPlace?: boolean;
  onLoadSkill: (skill: EmployeeSkill) => void;
  onEditSkill: (skill: EmployeeSkill) => void;
  /** The Skills + (and a personal skill's edit goes through `onEditSkill`). */
  onTeachSkill: () => void;
  /** The Automations +: opens the new-automation screen on this persona. */
  onNewAutomation: () => void;
  /** The Recent conversations +: a new chat with this persona alone. */
  onNewChat: () => void;
  /** An automation's name: ALWAYS its own page. */
  onOpenAutomation: (automation: EmployeePersonaAutomation) => void;
  /** The persona's run history feeds the Automations section's thread rows. */
  client: ReturnType<typeof createClient> | null;
  conversationView: ConversationGroupsView;
  historyRefreshToken: number;
  /** A result-thread row under an automation: opens that conversation. */
  onOpenHistoryConversation: (conversationId: string) => void;
  /** Render the Tools section only with DEBUG on (`me.can_debug && debugView`). */
  showTools: boolean;
  /** The header is a toggle — clicking it closes this card. */
  onCollapse: () => void;
}

export default function WorkforcePersonaCard({
  persona,
  skills,
  skillsLoading,
  loadsInPlace = false,
  onLoadSkill,
  onEditSkill,
  onTeachSkill,
  onNewAutomation,
  onNewChat,
  onOpenAutomation,
  client,
  conversationView,
  historyRefreshToken,
  onOpenHistoryConversation,
  showTools,
  onCollapse,
}: Props) {
  const headerDotId = useId();
  const [skillsExpanded, toggleSkills] = usePersonaCardSection(persona.id, "skills");
  // The caller's own (personal) skills come first,
  // independently of whatever order `skills` arrives in.
  const hasPersonal = skills.some((s) => s.personal);
  const ordered = !hasPersonal
    ? skills
    : // Ternary, not `Number(b.personal) - Number(a.personal)`: `EmployeeSkill.personal` is an OPTIONAL field
      // (`personal?: boolean`) — when it's absent, `Number(undefined)`
      // is `NaN`, `NaN - Number(...)` is `NaN`, and a `NaN` comparator
      // result is coerced to `+0` (no reorder at all), silently
      // re-introducing the exact symptom this sort exists to
      // prevent.
      [...skills].sort((a, b) => (b.personal ? 1 : 0) - (a.personal ? 1 : 0));
  // The persona's group, as the sidebar has loaded it: its rows (delivery
  // threads included) give the aggregate dot.
  const group = conversationView.groups.find((g) => g.key === personaGroupKey(persona.id));
  const aggregate = aggregateActivity(group?.conversations ?? []);
  // `automations` defaults server-side to [] but is an OPTIONAL field in the
  // generated type (Pydantic default), hence the `?? []` (mirrors
  // ConversationListItem.tsx's identical `conversation.personas ?? []`).
  const automations = persona.automations ?? [];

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
        aria-label={`Collapse persona ${persona.name}`}
        aria-expanded={true}
        aria-describedby={aggregate ? headerDotId : undefined}
        data-workforce-toggle={persona.id}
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
        <PersonaAvatar name={persona.name} iconUrl={persona.icon_url} />
        <div style={{ minWidth: 0, flex: 1 }}>
          <div
            style={{
              fontSize: 12.5,
              fontWeight: 500,
              color: "var(--color-accent-text)",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {persona.name}
          </div>
          <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 2 }}>
            {formatWorkforceSubtitle(skills.length, automations.length)}
          </div>
        </div>
        {aggregate && (
          <ConversationActivityDot
            id={headerDotId}
            activity={aggregate.activity}
            count={aggregate.count}
          />
        )}
      </button>

      <WorkforceRecentConversations
        persona={persona}
        view={conversationView}
        onNewChat={onNewChat}
      />

      <WorkforceAutomationsSection
        client={client}
        persona={persona}
        view={conversationView}
        refreshToken={historyRefreshToken}
        onNewAutomation={onNewAutomation}
        onOpenAutomation={onOpenAutomation}
        onOpenThread={onOpenHistoryConversation}
      />

      <WorkforceCollapsibleSection
        label="Skills"
        count={skills.length}
        hint="invoke with /"
        expanded={skillsExpanded}
        onToggle={toggleSkills}
        action={{ label: `Teach ${persona.name} a skill`, onClick: onTeachSkill }}
        testId="workforce-skills"
      >
        {ordered.length === 0 && (
          <div style={{ padding: "2px 4px", fontSize: 11, color: "var(--color-text-secondary)" }}>
            {skillsLoading ? "Loading…" : "No skills yet."}
          </div>
        )}
        {ordered.map((skill) => (
          <WorkforceSkillRow
            key={skill.id}
            skill={skill}
            loadsInPlace={loadsInPlace}
            onLoad={() => onLoadSkill(skill)}
            onEdit={skill.personal ? () => onEditSkill(skill) : undefined}
          />
        ))}
      </WorkforceCollapsibleSection>

      {/* Last: the tools the persona's own run works with, by server. */}
      {showTools && (
        <WorkforceToolsSection
          key={persona.id}
          personaId={persona.id}
          servers={persona.servers ?? []}
        />
      )}
    </div>
  );
}
