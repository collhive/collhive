import type { CollHiveClient } from "@collhive/api-client";
import type { AutomationOut } from "@collhive/types";
import { useAutomationBlockCatalog } from "../useAutomationBlockCatalog";
import { useAutomationPersonalSkills } from "../useAutomationPersonalSkills";
import { useAutomationToolApprovals } from "../useAutomationToolApprovals";
import AutomationGraphComposer from "./AutomationGraphComposer";
import AutomationToolApprovals from "./AutomationToolApprovals";

interface Props {
  client: CollHiveClient;
  /** The lean list row of the automation to open (its persona rides on it). */
  automation: AutomationOut;
  onBack: () => void;
  /** The back button's label; defaults to the composer's own ("Automations"). */
  backLabel?: string;
  onServerAutomationChanged: (updated: AutomationOut) => void;
  /** Rename the automation from the toolbar; the host updates `automation`. */
  onRename?: (name: string) => Promise<void>;
  /** Passed through to the composer: whether it holds unsaved edits. */
  onDirtyChange?: (dirty: boolean) => void;
}

/**
 * The employee host of the shared composer for ONE of their own
 * automations: fetches the catalogue scoped to the
 * automation's persona — admin blocks it can run, never one whose skill the
 * persona does not offer — plus the owner's personal skills on that persona
 * (the "Your skills" group), then hands both to `AutomationGraphComposer`.
 * The persona is shown read-only in the toolbar: it was chosen at create
 * and cannot be changed.
 */
export default function OwnAutomationComposer({
  client,
  automation,
  onBack,
  backLabel,
  onServerAutomationChanged,
  onRename,
  onDirtyChange,
}: Props) {
  const catalog = useAutomationBlockCatalog(client, { automation_id: automation.id });
  const skills = useAutomationPersonalSkills(client, automation.id);

  // The tools of a step that write or ask need the owner's approval; the
  // hook asks once after a save and keeps a hint for what is still unapproved.
  const approvals = useAutomationToolApprovals(client, automation);

  const handleChanged = (updated: AutomationOut) => {
    onServerAutomationChanged(updated);
    void approvals.refresh(updated, true);
  };

  if (catalog.loading || skills.loading) {
    return (
      <div
        style={{
          padding: 20,
          fontSize: 12,
          fontFamily: "var(--font-composer-mono)",
          color: "var(--color-composer-text-dim-2)",
          background: "var(--color-composer-canvas)",
          flex: 1,
          minHeight: 0,
        }}
      >
        Loading…
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      <AutomationToolApprovals approvals={approvals} />
      <div style={{ flex: 1, minHeight: 0 }}>
        <AutomationGraphComposer
          automationId={automation.id}
          title={automation.display_name}
          initialSteps={automation.steps}
          statusForDirty={(dirty) =>
            dirty || !(automation.enabled && automation.status === "active") ? "editing" : "active"
          }
          onRename={onRename}
          titleExtra={
            automation.persona_name ? (
              <span
                data-testid="automation-persona-chip"
                title="Every step runs as this persona. It can't be changed."
                style={{
                  fontFamily: "var(--font-composer-mono)",
                  fontSize: 10,
                  color: "var(--color-composer-text-dim-2)",
                }}
              >
                Runs as {automation.persona_name}
              </span>
            ) : undefined
          }
          blocksByColumn={catalog.blocksByColumn}
          blockById={catalog.blockById}
          personalSkills={skills.personalSkills}
          client={client}
          onBack={onBack}
          backLabel={backLabel}
          onDirtyChange={onDirtyChange}
          onServerAutomationChanged={handleChanged}
          stepToolApprovals={approvals.entryFor}
        />
      </div>
    </div>
  );
}
