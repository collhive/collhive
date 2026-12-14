import type { EmployeePersona } from "@collhive/types";
import { type ConversationGroupsView, personaGroupKey } from "../conversationGroupsView";
import { usePersonaCardSection } from "../hooks/usePersonaCardSection";
import ConversationGroupList from "./ConversationGroupList";
import WorkforceCollapsibleSection from "./WorkforceCollapsibleSection";

/**
 * The persona card's "Recent conversations" toggle (replacing the
 * "Recent" block and History): one list of this persona's conversations
 * from the sidebar's group (the 10 newest, then the group's own "Show all" and
 * load-more paging, and its delete-all), with a **+** in the header that starts
 * a new chat with this persona alone. Open by default.
 *
 * An automation's RESULT thread (a conversation a run delivered into, not its
 * run log) is not listed here - it sits under its automation in the card's
 * Automations section. `ConversationSummary.automation_run_id` marks one; the
 * header count and "Show all" use the group's `delivery_count` so they stay
 * honest about rows that are not loaded.
 *
 * Nor is an automation's run log: it is the "Run log" row under
 * that automation (`run_log_conversation_id`), and the count excludes it
 * (`run_log_count`). A run log whose automation is not on the card (dormant)
 * is in the "Other" group, not this one, and is unaffected.
 */
interface Props {
  persona: EmployeePersona;
  view: ConversationGroupsView;
  onNewChat: () => void;
}

export default function WorkforceRecentConversations({ persona, view, onNewChat }: Props) {
  const [expanded, toggle] = usePersonaCardSection(persona.id, "recent");
  const group = view.groups.find((g) => g.key === personaGroupKey(persona.id));
  // Rows the card lists under Automations instead: result threads and run logs.
  // The server counted them (`delivery_count`, `run_log_count`);
  // a run log whose automation is not on this card is in "Other", not here.
  const excluded = (group?.delivery_count ?? 0) + (group?.run_log_count ?? 0);
  // The server lists EVERY run log of a persona group under Automations (it is in
  // a `p:` group only when its automation is on that card), so Recent drops every
  // monitoring row without consulting `persona.automations`, which can be stale
  // right after a first run created the log. A dormant automation's run log is in
  // "Other", never here.
  const listed = (group?.conversations ?? []).filter(
    (c) => c.is_monitoring !== true && c.automation_run_id == null
  );

  return (
    <WorkforceCollapsibleSection
      label="Recent conversations"
      count={Math.max(0, (group?.total ?? 0) - excluded)}
      expanded={expanded}
      onToggle={toggle}
      action={{ label: `New chat with ${persona.name}`, onClick: onNewChat }}
      testId="workforce-recent"
    >
      <ConversationGroupList
        group={group}
        view={view}
        conversations={listed}
        excluded={excluded}
        label={null}
      />
    </WorkforceCollapsibleSection>
  );
}
