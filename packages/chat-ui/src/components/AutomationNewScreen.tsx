import type { CollHiveClient } from "@collhive/api-client";
import type { AutomationBlockOut, AutomationOut, BlueprintOut } from "@collhive/types";
import { ArrowLeft } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { apiErrorMessage } from "../apiError";
import { useAutomationToolApprovals } from "../useAutomationToolApprovals";
import AutomationBlueprintStrip from "./AutomationBlueprintStrip";
import AutomationEnableWritesNote from "./AutomationEnableWritesNote";
import AutomationParamsForm, { type AutomationParamsFormValue } from "./AutomationParamsForm";
import AutomationToolApprovalDialog from "./AutomationToolApprovalDialog";

interface Props {
  client: CollHiveClient;
  /**
   * The persona whose Workforce card opened this screen —
   * "build your own" creates the automation ON it (shown read-only below;
   * it is never changeable). Null when reached any other way.
   */
  persona?: { id: string; name: string } | null;
  /** Leave the creation screen entirely, back to chat. */
  onClose: () => void;
  /**
   * "build your own" — the shared
   * composer for a PRIVATE automation. Reuses the existing
   * `AutomationsScreen` creation path verbatim —
   * the caller wires this to open that screen already primed to its own
   * "+ New" starter flow, rather than a second implementation of the
   * composer here (one composer component, two hosts — this screen is
   * not a third).
   */
  onBuildOwn: () => void;
  /** A blueprint was enabled — the new instance now exists. The caller
   * navigates to `AutomationInstanceScreen` for it. */
  onEnabled: (automation: AutomationOut) => void;
  /**
   * A blueprint pill for one the caller has ALREADY enabled was clicked
   * — navigates straight to `AutomationInstanceScreen`
   * instead of opening the enable form, which would otherwise submit
   * straight into `enable_blueprint`'s own "already enabled" 409.
   */
  onOpenExisting: (blueprintId: string) => void;
}

/**
 * The composer
 * mirror's creation surface: a blueprint strip (published-or-mine,
 * `enableable`-gated) that opens a params/schedule enable form, or "build
 * your own" for a private automation via the existing composer.
 */
export default function AutomationNewScreen({
  client,
  persona = null,
  onClose,
  onBuildOwn,
  onEnabled,
  onOpenExisting,
}: Props) {
  const [blueprints, setBlueprints] = useState<BlueprintOut[]>([]);
  const [blockById, setBlockById] = useState<Map<string, AutomationBlockOut>>(new Map());
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<BlueprintOut | null>(null);
  const [enabling, setEnabling] = useState(false);
  const [enableError, setEnableError] = useState<string | null>(null);
  // A template that writes asks its enabler to approve the tools for their own
  // instance, right after enabling; leaving the dialog without approving is allowed.
  const [justEnabled, setJustEnabled] = useState<AutomationOut | null>(null);
  const [approving, setApproving] = useState(false);
  const approvals = useAutomationToolApprovals(client, justEnabled);

  useEffect(() => {
    if (approving && justEnabled && approvals.open === null) onEnabled(justEnabled);
  }, [approving, justEnabled, approvals.open, onEnabled]);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const [bps, actionBlocks, triggerBlocks, deliveryBlocks] = await Promise.all([
        client.listBlueprints(),
        client.listAutomationBlocks("action"),
        client.listAutomationBlocks("trigger"),
        client.listAutomationBlocks("delivery"),
      ]);
      setBlueprints(bps);
      const map = new Map<string, AutomationBlockOut>();
      for (const b of [...actionBlocks, ...triggerBlocks, ...deliveryBlocks]) {
        map.set(b.id, b);
      }
      setBlockById(map);
    } catch {
      setBlueprints([]);
    } finally {
      setLoading(false);
    }
  }, [client]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  // Escape backs out one level at a time (mirrors
  // AutomationsScreen.tsx's own Escape guard): deselects an open enable
  // form first, only closing the whole screen when nothing is open.
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      if (selected !== null) {
        setSelected(null);
        return;
      }
      onClose();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [selected, onClose]);

  async function handleEnable(value: AutomationParamsFormValue) {
    if (!selected) return;
    setEnabling(true);
    setEnableError(null);
    try {
      const params: Record<string, Record<string, unknown>> = { ...value.params };
      if (value.scheduleStepId && value.schedule) {
        params[value.scheduleStepId] = {
          ...params[value.scheduleStepId],
          ...value.schedule,
        };
      }
      const automation = await client.enableBlueprint(selected.id, { params });
      if (automation.needs_tool_approval) {
        setJustEnabled(automation);
        await approvals.refresh(automation, true);
        setApproving(true);
      } else {
        onEnabled(automation);
      }
    } catch (e) {
      setEnableError(apiErrorMessage(e, "Failed to enable this automation."));
    } finally {
      setEnabling(false);
    }
  }

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        width: "100%",
        background: "var(--color-ink)",
      }}
    >
      <div
        style={{
          height: 48,
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 12,
          padding: "0 16px",
          background: "var(--color-chrome)",
          borderBottom: "1px solid var(--color-border-dark)",
        }}
      >
        <button
          type="button"
          onClick={onClose}
          style={{
            background: "none",
            border: "none",
            padding: 0,
            fontFamily: "var(--font-mono)",
            fontSize: 11,
            color: "var(--color-text-secondary)",
            cursor: "pointer",
          }}
        >
          <ArrowLeft
            size={12}
            aria-hidden="true"
            style={{ verticalAlign: "-2px", marginRight: 4 }}
          />
          Back to chat
        </button>
        <span style={{ fontSize: 14, fontWeight: 500, color: "var(--color-text-primary)" }}>
          New automation
        </span>
        {persona && (
          <span
            data-testid="automation-new-persona"
            style={{
              fontSize: 11,
              color: "var(--color-text-secondary)",
              fontFamily: "var(--font-mono)",
            }}
          >
            on {persona.name}
          </span>
        )}
      </div>

      {!loading && (
        <AutomationBlueprintStrip
          blueprints={blueprints}
          onSelect={(bp) => {
            if (bp.enabled_for_me) {
              onOpenExisting(bp.id);
              return;
            }
            setSelected(bp);
            setEnableError(null);
          }}
          onBuildOwn={onBuildOwn}
        />
      )}

      <div style={{ flex: 1, overflowY: "auto", padding: "32px 24px" }}>
        {loading ? (
          <div style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>Loading…</div>
        ) : selected ? (
          <div
            style={{
              maxWidth: 720,
              margin: "0 auto",
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ fontSize: 14, fontWeight: 500, color: "var(--color-text-primary)" }}>
              Enable "{selected.display_name}"
            </div>
            <div style={{ fontSize: 12, color: "var(--color-text-secondary)", lineHeight: 1.5 }}>
              Your instance of the admin blueprint — your schedule, your params, runs as you.
            </div>
            <AutomationEnableWritesNote blueprint={selected} />
            <AutomationParamsForm
              steps={selected.steps ?? []}
              blockById={blockById}
              submitLabel="Enable"
              submitting={enabling}
              error={enableError}
              onSubmit={(value) => void handleEnable(value)}
              onCancel={() => setSelected(null)}
              previewSchedule={client.previewSchedule}
            />
          </div>
        ) : (
          <div
            style={{
              maxWidth: 720,
              margin: "0 auto",
              fontSize: 12,
              color: "var(--color-text-secondary)",
              lineHeight: 1.6,
            }}
          >
            Pick a blueprint above to enable your own instance of it, or{" "}
            <button
              type="button"
              onClick={onBuildOwn}
              style={{
                background: "none",
                border: "none",
                color: "var(--color-accent-text)",
                cursor: "pointer",
                fontSize: 12,
                padding: 0,
                textDecoration: "underline",
              }}
            >
              build your own
            </button>{" "}
            from scratch.
          </div>
        )}
      </div>
      {approvals.open && (
        <AutomationToolApprovalDialog
          key={approvals.open.stepId}
          asks={approvals.open.asks}
          busy={approvals.busy}
          error={approvals.error}
          onApprove={(tools) => void approvals.approve(tools)}
          onCancel={approvals.close}
        />
      )}
    </div>
  );
}
