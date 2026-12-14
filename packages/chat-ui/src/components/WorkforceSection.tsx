import type { createClient } from "@collhive/api-client";
import type { EmployeeSkill } from "@collhive/chat-core";
import { aggregateActivity } from "@collhive/chat-core";
import type { EmployeePersona, EmployeePersonaAutomation } from "@collhive/types";
import { useEffect, useLayoutEffect, useRef } from "react";
import { type ConversationGroupsView, personaGroupKey } from "../conversationGroupsView";
import type { WorkforceOpenKeys } from "../hooks/useWorkforceOpenKeys";
import ConversationSectionHeader from "./ConversationSectionHeader";
import WorkforceConversationGroup from "./WorkforceConversationGroup";
import WorkforcePersonaCard from "./WorkforcePersonaCard";
import WorkforcePersonaRow from "./WorkforcePersonaRow";

/**
 * The Workforce sidebar's Personas section.
 * Any number of cards may be open at once
 * (each card and group header is its own toggle). The auto-open
 * target (the persona pinned/scoped on the open conversation) is ADDED to the open set
 * whenever it changes (switching conversations) and never closes anything
 * else; a user's own close wins until the target next changes — open state
 * is not persisted across reloads.
 */
interface Props {
  personas: EmployeePersona[];
  skills: EmployeeSkill[];
  /** True while `GET /api/skills` is still in flight. */
  skillsLoading: boolean;
  defaultExpandedPersonaId: string | null;
  /** The personas of the open conversation; a skill click on their cards loads in place. */
  openConversationPersonaIds?: string[];
  onLoadSkill: (persona: EmployeePersona, skill: EmployeeSkill) => void;
  /** Opens the teach-a-skill page for this persona.
   * `editingSkill` is null for a fresh skill (the `+ Teach a skill` row),
   * or the skill being edited (a personal skill row's `edit` affordance). */
  onTeachSkill: (persona: EmployeePersona, editingSkill: EmployeeSkill | null) => void;
  /** The Automations + on a persona's card creates the automation ON that persona. */
  onNewAutomation: (persona: EmployeePersona) => void;
  /** The Recent conversations + starts a new chat with that persona alone. */
  onNewChat: (persona: EmployeePersona) => void;
  /** An automation's name on a card was clicked: opens its page, always. */
  onOpenAutomation: (persona: EmployeePersona, automation: EmployeePersonaAutomation) => void;
  /** The persona track record's History section — threaded straight through to the expanded persona card. */
  client: ReturnType<typeof createClient> | null;
  /** The persona-partitioned conversation groups: each persona
   * card lists its own; combined groups follow the cards, "Other
   * conversations" closes the section. */
  conversationView: ConversationGroupsView;
  historyRefreshToken: number;
  onOpenHistoryConversation: (conversationId: string) => void;
  /** Render each open card's Tools section — only when the
   * employee may use DEBUG and has it on (`me.can_debug && debugView`). */
  showTools: boolean;
  /** Which cards are open — owned by `ChatScreen` (see `useWorkforceOpenKeys`). */
  workforceOpen: WorkforceOpenKeys;
}

export default function WorkforceSection({
  personas,
  skills,
  skillsLoading,
  defaultExpandedPersonaId,
  openConversationPersonaIds,
  onLoadSkill,
  onTeachSkill,
  onNewAutomation,
  onNewChat,
  onOpenAutomation,
  client,
  conversationView,
  historyRefreshToken,
  onOpenHistoryConversation,
  showTools,
  workforceOpen,
}: Props) {
  // ONE source of truth for which card is open: the group that holds the
  // open conversation when it is in a loaded group (its persona's card, a
  // combined group or "Other"), else the persona the conversation selected
  // (`defaultExpandedPersonaId`, e.g. a just-created conversation the groups
  // do not list yet). The target is ADDED to the open set whenever IT
  // changes — not on every render — so a user's own close wins until then.
  const selectedId = conversationView.selectedId;
  const home =
    selectedId === null
      ? undefined
      : conversationView.groups.find((g) => g.conversations.some((c) => c.id === selectedId));
  const homeId = home ? (home.kind === "persona" ? home.persona_ids[0] : home.key) : null;
  const target = homeId ?? defaultExpandedPersonaId;
  // Open keys: persona ids and the non-persona group keys share the set.
  // The set lives in `ChatScreen` (`useWorkforceOpenKeys`) so it survives the
  // collapsed sidebar, which unmounts this.
  const { openKeys, setOpen: setOpenKey, applyTarget } = workforceOpen;
  useLayoutEffect(() => {
    applyTarget(target);
  }, [applyTarget, target]);

  // Keyboard focus: a toggle swaps a row for a card (or back), unmounting the
  // button that had focus — so land focus on its replacement.
  const focusKey = useRef<string | null>(null);
  useEffect(() => {
    const key = focusKey.current;
    if (key === null) return;
    focusKey.current = null;
    for (const el of document.querySelectorAll<HTMLElement>("[data-workforce-toggle]")) {
      if (el.dataset.workforceToggle === key) {
        el.focus();
        break;
      }
    }
  });
  const setOpen = (key: string, open: boolean) => {
    focusKey.current = key;
    setOpenKey(key, open);
  };

  const extraGroups = conversationView.groups.filter((g) => g.kind !== "persona");
  if (personas.length === 0 && extraGroups.length === 0) return null;

  return (
    <>
      {personas.length > 0 && <ConversationSectionHeader label="Personas" />}
      {personas.map((persona) => {
        // A skill belongs under every connected persona that
        // offers it (`persona_ids`), not under its backing group's persona.
        const personaSkills = skills.filter((s) => s.persona_ids?.includes(persona.id));
        if (openKeys.has(persona.id)) {
          return (
            <WorkforcePersonaCard
              key={persona.id}
              persona={persona}
              skills={personaSkills}
              skillsLoading={skillsLoading}
              loadsInPlace={openConversationPersonaIds?.includes(persona.id) === true}
              onLoadSkill={(skill) => onLoadSkill(persona, skill)}
              onEditSkill={(skill) => onTeachSkill(persona, skill)}
              onTeachSkill={() => onTeachSkill(persona, null)}
              onNewAutomation={() => onNewAutomation(persona)}
              onNewChat={() => onNewChat(persona)}
              onOpenAutomation={(automation) => onOpenAutomation(persona, automation)}
              client={client}
              conversationView={conversationView}
              historyRefreshToken={historyRefreshToken}
              onOpenHistoryConversation={onOpenHistoryConversation}
              showTools={showTools}
              onCollapse={() => setOpen(persona.id, false)}
            />
          );
        }
        return (
          <WorkforcePersonaRow
            key={persona.id}
            persona={persona}
            skillCount={personaSkills.length}
            aggregate={aggregateActivity(
              conversationView.groups.find((g) => g.key === personaGroupKey(persona.id))
                ?.conversations ?? []
            )}
            onExpand={() => setOpen(persona.id, true)}
          />
        );
      })}
      {extraGroups.map((group) => (
        <WorkforceConversationGroup
          key={group.key}
          group={group}
          personas={personas}
          expanded={openKeys.has(group.key)}
          onExpand={() => setOpen(group.key, true)}
          onCollapse={() => setOpen(group.key, false)}
          view={conversationView}
        />
      ))}
    </>
  );
}
