import { ApiError, type createClient } from "@collhive/api-client";
import type { EmployeeSkill } from "@collhive/chat-core";
import type {
  ConversationGroup,
  EmployeePersona,
  EmployeePersonaAutomation,
} from "@collhive/types";
import { type Ref, useState } from "react";
import { apiErrorMessage } from "../apiError";
import type { ConversationGroupsView } from "../conversationGroupsView";
import type { WorkforceOpenKeys } from "../hooks/useWorkforceOpenKeys";
import DashboardEntry from "./DashboardEntry";
import DeleteConversationModal from "./DeleteConversationModal";
import DeleteGroupConfirmModal from "./DeleteGroupConfirmModal";
import WorkforceSection from "./WorkforceSection";

interface Props {
  /** The persona-partitioned conversation groups (decision
   * 2026-10-20) — each persona card's "Recent conversations", the combined
   * groups and "Other conversations". The former flat list is gone. */
  conversationGroups: Omit<
    ConversationGroupsView,
    | "selectedId"
    | "onSelect"
    | "onRequestDelete"
    | "onTogglePin"
    | "onRename"
    | "onRequestDeleteGroup"
  >;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onDelete: (id: string) => void;
  /** Deletes the group's conversations except pinned ones and automation run
   * logs (the sidebar confirms first). */
  onDeleteGroup: (key: string, expectedCount: number) => Promise<void>;
  onTogglePin: (id: string, pinned: boolean) => void;
  onRename: (id: string, title: string) => Promise<void>;
  collapsed: boolean;
  onToggleCollapse: () => void;
  /** The collapsed rail's `›` button, so the screen can move focus onto it
   * when it folds the sidebar away. */
  railToggleRef?: Ref<HTMLButtonElement>;
  /** The Workforce panel's Personas section. */
  personas: EmployeePersona[];
  skills: EmployeeSkill[];
  /** True while `GET /api/skills` is still in flight (`useSkills().loading`)
   * — the expanded persona card shows a neutral "Loading…" instead of "No
   * skills yet." until it settles. */
  skillsLoading: boolean;
  defaultExpandedPersonaId: string | null;
  /** Show each open persona card's Tools section — `me.can_debug && debugView`. */
  showTools: boolean;
  /** Open Workforce cards, owned by `ChatScreen` so they survive the sidebar collapsing to its rail. */
  workforceOpen: WorkforceOpenKeys;
  /** The personas of the open conversation; a skill click on their cards loads in place. */
  openConversationPersonaIds?: string[];
  onLoadSkill: (persona: EmployeePersona, skill: EmployeeSkill) => void;
  onTeachSkill: (persona: EmployeePersona, editingSkill: EmployeeSkill | null) => void;
  onNewAutomation: (persona: EmployeePersona) => void;
  onNewChat: (persona: EmployeePersona) => void;
  /** A persona's Running row was clicked. */
  onOpenAutomation: (persona: EmployeePersona, automation: EmployeePersonaAutomation) => void;
  /** The persona track record's History section — threaded straight through to the expanded persona card. */
  client: ReturnType<typeof createClient> | null;
  historyRefreshToken: number;
  onOpenHistoryConversation: (conversationId: string) => void;
  /** The Dashboard entry above the personas: its screen is open, how many items need the
   * employee, and the click. */
  dashboardActive: boolean;
  dashboardNeedsCount: number;
  dashboardCountsCut?: boolean;
  onOpenDashboard: () => void;
}

export default function ConversationsSidebar({
  conversationGroups,
  selectedId,
  onSelect,
  onNew,
  onDelete,
  onDeleteGroup,
  onTogglePin,
  onRename,
  collapsed,
  onToggleCollapse,
  railToggleRef,
  personas,
  skills,
  skillsLoading,
  defaultExpandedPersonaId,
  showTools,
  workforceOpen,
  openConversationPersonaIds,
  onLoadSkill,
  onTeachSkill,
  onNewAutomation,
  onNewChat,
  onOpenAutomation,
  client,
  historyRefreshToken,
  onOpenHistoryConversation,
  dashboardActive,
  dashboardNeedsCount,
  dashboardCountsCut = false,
  onOpenDashboard,
}: Props) {
  // The group whose delete-all confirm is open — kept by key, so the count the
  // dialog shows is always the live group's (it changes after a refused delete).
  const [deletingKey, setDeletingKey] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const deletingGroup = conversationGroups.groups.find((g) => g.key === deletingKey) ?? null;
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const conversationView: ConversationGroupsView = {
    ...conversationGroups,
    selectedId,
    onSelect,
    onRequestDelete: setDeletingId,
    onTogglePin,
    onRename,
    onRequestDeleteGroup: (group) => {
      setDeleteError(null);
      setDeletingKey(group.key);
    },
  };

  function closeDeleteGroup() {
    setDeletingKey(null);
    setDeleteError(null);
  }

  async function handleDeleteGroup(group: ConversationGroup) {
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await onDeleteGroup(group.key, group.deletable_count);
      closeDeleteGroup();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // The group changed since the confirm opened: nothing was deleted.
        // Reload it; the dialog re-reads the new count and asks again.
        await conversationGroups.onRefresh();
        setDeleteError("This group changed. Check the new number and confirm again.");
      } else {
        setDeleteError(apiErrorMessage(err, "Couldn't delete the conversations. Try again."));
      }
    } finally {
      setDeleteBusy(false);
    }
  }

  if (collapsed) {
    return (
      <div
        style={{
          width: 28,
          flexShrink: 0,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          paddingTop: 8,
          borderRight: "1px solid var(--color-border-dark)",
          background: "var(--color-chrome)",
        }}
      >
        <button
          type="button"
          ref={railToggleRef}
          onClick={onToggleCollapse}
          title="Expand sidebar"
          aria-label="Expand sidebar"
          style={{
            background: "none",
            border: "none",
            color: "var(--color-text-secondary)",
            cursor: "pointer",
            fontSize: 16,
            padding: 4,
            lineHeight: 1,
          }}
        >
          ›
        </button>
      </div>
    );
  }

  return (
    <>
      <aside
        style={{
          width: 272,
          flexShrink: 0,
          display: "flex",
          flexDirection: "column",
          borderRight: "1px solid var(--color-border-dark)",
          background: "var(--color-chrome)",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            height: 48,
            padding: "0 8px 0 12px",
            gap: 8,
            borderBottom: "1px solid var(--color-border-dark)",
            flexShrink: 0,
          }}
        >
          <button
            type="button"
            onClick={onNew}
            disabled={selectedId === null}
            style={{
              flex: 1,
              background:
                selectedId === null
                  ? "transparent"
                  : "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
              border: `1px solid ${selectedId === null ? "var(--color-border-dark)" : "var(--color-border-accent)"}`,
              height: 30,
              padding: "0 8px",
              fontSize: 11,
              color:
                selectedId === null ? "var(--color-text-secondary)" : "var(--color-accent-text)",
              cursor: selectedId === null ? "default" : "pointer",
              letterSpacing: "0.04em",
              fontFamily: "inherit",
            }}
          >
            + New
          </button>
          <button
            type="button"
            onClick={onToggleCollapse}
            title="Collapse sidebar"
            aria-label="Collapse sidebar"
            style={{
              background: "none",
              border: "none",
              color: "var(--color-text-secondary)",
              cursor: "pointer",
              fontSize: 16,
              padding: 4,
              flexShrink: 0,
              lineHeight: 1,
            }}
          >
            ‹
          </button>
        </div>

        <div style={{ flex: 1, overflowY: "auto", padding: "4px 8px 8px" }}>
          <DashboardEntry
            active={dashboardActive}
            needsCount={dashboardNeedsCount}
            countCut={dashboardCountsCut}
            onOpen={onOpenDashboard}
          />
          <WorkforceSection
            personas={personas}
            skills={skills}
            skillsLoading={skillsLoading}
            defaultExpandedPersonaId={defaultExpandedPersonaId}
            showTools={showTools}
            workforceOpen={workforceOpen}
            openConversationPersonaIds={openConversationPersonaIds}
            onLoadSkill={onLoadSkill}
            onTeachSkill={onTeachSkill}
            onNewAutomation={onNewAutomation}
            onNewChat={onNewChat}
            onOpenAutomation={onOpenAutomation}
            client={client}
            conversationView={conversationView}
            historyRefreshToken={historyRefreshToken}
            onOpenHistoryConversation={onOpenHistoryConversation}
          />
        </div>
      </aside>

      {deletingGroup !== null && (
        <DeleteGroupConfirmModal
          groupName={deletingGroup.name}
          count={deletingGroup.deletable_count}
          keepsResultThreads={deletingGroup.kind === "persona"}
          error={deleteError}
          busy={deleteBusy}
          onConfirm={() => void handleDeleteGroup(deletingGroup)}
          onCancel={closeDeleteGroup}
        />
      )}
      {deletingId !== null && (
        <DeleteConversationModal
          onConfirm={() => {
            onDelete(deletingId);
            setDeletingId(null);
          }}
          onCancel={() => setDeletingId(null)}
        />
      )}
    </>
  );
}
