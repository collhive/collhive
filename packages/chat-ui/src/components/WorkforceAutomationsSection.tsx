import type { createClient } from "@collhive/api-client";
import { usePersonaHistory } from "@collhive/chat-core";
import type {
  EmployeePersona,
  EmployeePersonaAutomation,
  EmployeePersonaHistoryRun,
} from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { type ConversationGroupsView, personaGroupKey } from "../conversationGroupsView";
import { usePersonaCardSection } from "../hooks/usePersonaCardSection";
import WorkforceAutomationThreadRow from "./WorkforceAutomationThreadRow";
import WorkforceCollapsibleSection from "./WorkforceCollapsibleSection";
import WorkforceRunLogRow from "./WorkforceRunLogRow";
import WorkforceRunningRow from "./WorkforceRunningRow";

/** How many result threads (or thread-less runs) an automation lists under its name. */
export const AUTOMATION_THREADS_SHOWN = 3;

const NOTE_STYLE = { padding: "2px 4px", fontSize: 11, color: "var(--color-text-secondary)" };

/**
 * The persona card's "Automations" toggle (replacing "Automations
 * running", the Skills section's "+ New automation" and "Recent runs"): one
 * block per automation (`persona.automations` - the blueprint instances, then
 * the caller's own) with a **+** in the header that opens a new one.
 *
 * A block is the automation's row - clicking its name ALWAYS opens its page -
 * and below it its result threads, newest first, at most
 * `AUTOMATION_THREADS_SHOWN`: each distinct delivery conversation of the
 * persona's recent runs (`GET /api/personas/{id}/history`, which covers the
 * caller's own automations too and returns up to 3 rows of each), labelled by
 * its LAST run. A run that produced no thread is a row of its own that opens
 * the page. The history is fetched when the card mounts and refetched on
 * `refreshToken` (a run settling, a conversation created) and whenever the
 * persona group's set of delivery rows changes (a scheduled run delivering while
 * the card is open): the group refetch is what tells the card about it, and the
 * header dot would otherwise point at a thread listed nowhere.
 *
 * After the result threads an automation that has a run log (`run_log_conversation_id`) lists one more row, "Run log": it is outside the
 * 3-row cap and opens the read-only monitoring conversation.
 */
interface Props {
  client: ReturnType<typeof createClient> | null;
  persona: EmployeePersona;
  view: ConversationGroupsView;
  refreshToken: number;
  onNewAutomation: () => void;
  onOpenAutomation: (automation: EmployeePersonaAutomation) => void;
  onOpenThread: (conversationId: string) => void;
}

/** The rows under one automation: its runs newest first, a thread once (at its last run). */
export function automationRows(
  runs: readonly EmployeePersonaHistoryRun[],
  blueprintId: string
): { run: EmployeePersonaHistoryRun; conversationId: string | null }[] {
  const seen = new Set<string>();
  const rows: { run: EmployeePersonaHistoryRun; conversationId: string | null }[] = [];
  for (const run of runs) {
    if (run.automation_id !== blueprintId) continue;
    const conversationId = run.conversation_id ?? null;
    if (conversationId !== null) {
      if (seen.has(conversationId)) continue;
      seen.add(conversationId);
    }
    rows.push({ run, conversationId });
  }
  return rows
    .sort((a, b) => Date.parse(b.run.started_at) - Date.parse(a.run.started_at))
    .slice(0, AUTOMATION_THREADS_SHOWN);
}

export default function WorkforceAutomationsSection({
  client,
  persona,
  view,
  refreshToken,
  onNewAutomation,
  onOpenAutomation,
  onOpenThread,
}: Props) {
  const group = view.groups.find((g) => g.key === personaGroupKey(persona.id));
  const loaded = group?.conversations ?? [];
  // A run log is in its own persona's group; another persona attaching the same
  // blueprint lists the row too, so its dot is looked up across every group.
  const allLoaded = view.groups.flatMap((g) => g.conversations);
  // One entry per delivery thread and its latest run: a new thread, or a new
  // run into a "single" thread, changes the key. It changes only when the
  // loaded rows do, and the history read does not touch them: no loop.
  const deliveryKey = loaded
    .filter((c) => c.automation_run_id != null && c.is_monitoring !== true)
    .map((c) => `${c.id}:${c.automation_run_id}`)
    .sort()
    .join(",");
  const lastDeliveryKey = useRef(deliveryKey);
  const [deliveryBump, setDeliveryBump] = useState(0);
  useEffect(() => {
    if (lastDeliveryKey.current === deliveryKey) return;
    lastDeliveryKey.current = deliveryKey;
    setDeliveryBump((n) => n + 1);
  }, [deliveryKey]);
  const { history, error, refetch } = usePersonaHistory(
    client,
    persona.id,
    refreshToken + deliveryBump
  );
  const [expanded, toggle] = usePersonaCardSection(persona.id, "automations");
  const automations = persona.automations ?? [];
  const runs = history?.runs ?? [];

  return (
    <WorkforceCollapsibleSection
      label="Automations"
      count={automations.length}
      expanded={expanded}
      onToggle={toggle}
      action={{ label: `New automation on ${persona.name}`, onClick: onNewAutomation }}
      testId="workforce-automations"
    >
      {automations.length === 0 && !error && <div style={NOTE_STYLE}>No automations yet.</div>}
      {error && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 6,
            padding: "2px 4px",
            borderLeft: "2px solid var(--color-error)",
          }}
        >
          {/* Ink text with an error rule: --color-error text on the card measured 4.1:1. */}
          <span style={{ fontSize: 11, color: "var(--color-text-primary)" }}>
            Couldn't load results.
          </span>
          <button
            type="button"
            onClick={() => void refetch()}
            data-testid="history-retry"
            style={{
              background: "none",
              border: "none",
              padding: 0,
              cursor: "pointer",
              fontSize: 9.5,
              color: "var(--color-accent-text)",
              fontFamily: "var(--font-mono)",
              letterSpacing: "0.04em",
            }}
          >
            retry
          </button>
        </div>
      )}
      {automations.map((automation) => {
        // The run log's conversation: the group's own monitoring row of this
        // automation (the server is the source of truth the moment a first run
        // creates it), else the id `persona.automations` carries.
        // `uq_automation_instances_blueprint_user` makes the blueprint id unambiguous.
        const runLog = allLoaded.find(
          (c) => c.is_monitoring === true && c.automation_id === automation.blueprint_id
        );
        const runLogId = runLog?.id ?? automation.run_log_conversation_id ?? null;
        return (
          <div
            key={automation.id}
            data-testid="workforce-automation"
            style={{ display: "flex", flexDirection: "column", gap: 1 }}
          >
            <WorkforceRunningRow
              automation={automation}
              onOpen={() => onOpenAutomation(automation)}
            />
            {automationRows(runs, automation.blueprint_id).map(({ run, conversationId }) => (
              <WorkforceAutomationThreadRow
                key={run.id}
                run={run}
                hasThread={conversationId !== null}
                selected={conversationId !== null && conversationId === view.selectedId}
                activity={
                  conversationId !== null
                    ? loaded.find((c) => c.id === conversationId)?.activity
                    : undefined
                }
                onOpen={() =>
                  conversationId !== null
                    ? onOpenThread(conversationId)
                    : onOpenAutomation(automation)
                }
              />
            ))}
            {runLogId !== null && (
              <WorkforceRunLogRow
                automationName={automation.display_name}
                selected={runLogId === view.selectedId}
                activity={runLog?.activity}
                onOpen={() => onOpenThread(runLogId)}
              />
            )}
          </div>
        );
      })}
    </WorkforceCollapsibleSection>
  );
}
