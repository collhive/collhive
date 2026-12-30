import type {
  AutomationBlockOut,
  AutomationOut,
  AutomationPersonalSkillOption,
  AutomationStepOut,
  GraphValidationIssue,
} from "@collhive/types";
import type { ReactNode } from "react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  type BoardColumnId,
  computeDraftFlags,
  fieldIsRenderedForStep,
  isPersonalSkillStep,
  mapGraphIssueCodeToField,
  PERSONAL_SKILL_DEFAULT_SCHEMA,
  personalSkillAsBlock,
  personalStepTitle,
} from "../automationBoardLogic";
import { CANVAS_ZOOM_DEFAULT, CANVAS_ZOOM_STEP, clampCanvasZoom } from "../automationCanvasLayout";
import { type AutomationDraftClient, useAutomationDraft } from "../useAutomationDraft";
import AutomationBlockPicker from "./AutomationBlockPicker";
import AutomationBoard from "./AutomationBoard";
import AutomationCanvas, { type CanvasPan } from "./AutomationCanvas";
import type { ComposerPath } from "./AutomationComposerPathsBar";
import AutomationComposerShell from "./AutomationComposerShell";
import type { ComposerStatus, ComposerView } from "./AutomationComposerToolbar";
import AutomationGraphIssuesPanel from "./AutomationGraphIssuesPanel";
import AutomationStepConfigPanel from "./AutomationStepConfigPanel";
import ComposerAlertBanner from "./ComposerAlertBanner";
import WebhookSecretReveal from "./WebhookSecretReveal";

export interface AutomationGraphComposerProps {
  /** The automation/blueprint id to open. */
  automationId: string;
  /** Instant chrome shown before the full graph-bearing detail resolves — mirrors whatever lean row/summary the host's own list already has (identical to the fetched detail's own `display_name` once it lands). */
  title: string;
  /**
   * The lean row/summary's own `steps`
   * — master rendered the paths-bar count label off the list row's steps
   * while the graph-bearing detail was still in flight ("0 steps · 0
   * triggers · 0 deliveries" never flashed); the extraction dropped that,
   * regressing to a visible flash of zeroes on every open. Optional — a
   * host with no lean steps handy (or none, e.g. a just-created blueprint)
   * simply keeps the zeroed placeholder until the real detail lands.
   */
  initialSteps?: AutomationStepOut[];
  /** Resolves the toolbar's status pill from the draft's dirty flag — the employee host derives "active"/"editing" off its own automation's `enabled`/`status`; the admin host derives "published"/"draft" off the blueprint's own `published` flag. Kept entirely caller-side so this component carries no notion of either vocabulary. */
  statusForDirty: (dirty: boolean) => ComposerStatus;
  /** Extra toolbar chrome after the status pill — e.g. the admin composer's attached-persona chip. */
  titleExtra?: ReactNode;
  /** A step's "Tool approvals" entry for its panel (own automations); null = none. */
  stepToolApprovals?: (stepId: string) => { needs: boolean; onOpen: () => void } | null;
  /** Rename the automation from the toolbar; omit to hide the pencil. The host owns the new name and passes it back as `title`. */
  onRename?: (name: string) => Promise<void>;
  /** Every fetchable block, grouped by the picker's own stage column. */
  blocksByColumn: Record<BoardColumnId, AutomationBlockOut[]>;
  /** block_id -> block, merged across every kind the host has fetched. */
  blockById: Map<string, AutomationBlockOut>;
  /**
   * The owner's personal skills on this automation's persona —
   * the picker's "Your skills" group. Only an employee's OWN automation
   * passes this; the admin blueprint composer never does.
   */
  personalSkills?: AutomationPersonalSkillOption[];
  /** The narrowed client surface `useAutomationDraft` needs — see that hook's `AutomationDraftClient` for why this is not the full `CollHiveClient`. */
  client: AutomationDraftClient;
  /** Leaves the composer — called once nothing is left to back out of internally (no armed picker, no selection, and the discard confirm — if the draft is dirty — has been accepted). */
  onBack: () => void;
  backLabel?: string;
  /** Called whenever this composer obtains a fresh server-truth `AutomationOut` of its own accord (a successful save, or a reload-after-conflict) — so the host can update whatever list/row state it's holding for this same automation. */
  onServerAutomationChanged?: (updated: AutomationOut) => void;
  /** Reports whether the draft holds unsaved edits (`useAutomationDraft`'s `dirty`), and false again when the composer unmounts (the employee chat panel asks "Discard changes?" before leaving while it is true). */
  onDirtyChange?: (dirty: boolean) => void;
}

/**
 * The shared graph-editing composer
 * ("one composer component, shared... each host supplies its own data
 * source... and toolbar copy"). Extracted verbatim from `AutomationsScreen`
 * (the single-automation shell), generalized over:
 *   - its data source (`client: AutomationDraftClient`, not a concrete
 *     `CollHiveClient` — the employee host passes the real one; the admin
 *     blueprint composer passes a small adapter over
 *     `client.admin.{save,validate}BlueprintGraph`/`getBlueprint`),
 *   - its toolbar status vocabulary (`statusForDirty`, not a baked-in
 *     enabled/status formula), and
 *   - its toolbar's extra chrome (`titleExtra`).
 * Everything else — Board/Canvas rendering, the block picker, the step
 * config panel, 422 issue pinning, the draft-validation "unreachable step"
 * flag, the conflict/confirm-required/other save-error banners, the
 * one-time webhook-secret reveal queue, and the Escape-key back-out chain
 * — is unchanged from the employee composer's own behavior.
 *
 * Owns its OWN detail fetch (`client.getAutomation(automationId)`) and its
 * OWN session-only UI state (selection, view/zoom/pan, armed picker,
 * confirms) — a host mounts this with `key={automationId}` so opening a
 * DIFFERENT automation gets a clean remount rather than needing to thread
 * a dozen manual resets through props (mirrors what `AutomationsScreen`'s
 * own `openAutomationView` used to do by hand).
 */
export default function AutomationGraphComposer({
  automationId,
  title,
  initialSteps,
  statusForDirty,
  titleExtra,
  stepToolApprovals,
  onRename,
  blocksByColumn,
  blockById: hostBlockById,
  personalSkills,
  client,
  onBack,
  backLabel,
  onServerAutomationChanged,
  onDirtyChange,
}: AutomationGraphComposerProps) {
  // The Board's actual data source (fidelity fix): the
  // list/summary the host renders before opening this composer is
  // deliberately lean (no edges/paths/blocked_write_tools) — every graph
  // affordance needs the real `getAutomation` detail.
  const [detail, setDetail] = useState<AutomationOut | null>(null);
  const [detailLoading, setDetailLoading] = useState(true);
  const detailReady = detail !== null;

  // biome-ignore lint/correctness/useExhaustiveDependencies: automationId/client are fixed for this component's lifetime — the host remounts it with key={automationId} for a different automation, so re-running this on every render of an otherwise-identical automationId/client would be pure waste, not a staleness fix.
  useEffect(() => {
    let cancelled = false;
    setDetailLoading(true);
    client
      .getAutomation(automationId)
      .then((d) => {
        if (!cancelled) setDetail(d);
      })
      .catch(() => {
        // swallow — the shell stays on its loading state; Escape/Back still
        // work to leave the stuck view.
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  // The schedule verdict of each scheduled trigger step that is not ok, kept after
  // its editor unmounts: a DEFINITE "invalid" keeps blocking Save once the step is
  // deselected; "pending" (a preview in flight) blocks only while the step is open.
  const [scheduleVerdicts, setScheduleVerdicts] = useState<Record<string, "invalid" | "pending">>(
    {}
  );
  const [view, setView] = useState<ComposerView>("board");
  const [zoomPercent, setZoomPercent] = useState(CANVAS_ZOOM_DEFAULT);
  const [canvasPan, setCanvasPan] = useState<CanvasPan>({ x: 0, y: 0 });
  const [armedColumn, setArmedColumn] = useState<BoardColumnId | null>(null);
  const [armedAnchorStepId, setArmedAnchorStepId] = useState<string | null>(null);
  const [confirmingDiscard, setConfirmingDiscard] = useState(false);
  const [confirmingReload, setConfirmingReload] = useState(false);
  const [showValidateClean, setShowValidateClean] = useState(false);

  const draftState = useAutomationDraft({
    client,
    automationId,
    automation: detail,
    onServerAutomationChanged: (updated) => {
      setDetail(updated);
      onServerAutomationChanged?.(updated);
    },
  });

  // biome-ignore lint/correctness/useExhaustiveDependencies: the callback is the host's; only a change of `dirty` is reported
  useEffect(() => {
    onDirtyChange?.(draftState.dirty);
  }, [draftState.dirty]);
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs on unmount only
  useEffect(() => () => onDirtyChange?.(false), []);

  // A personal-skill step points at ONE generic block shared by
  // every personal step, which no block list returns: add it (from the
  // options, else a default prompt schema) so the step's params editor and
  // card render; the skills' own names title the cards.
  const personalSkillNames = useMemo(
    () => new Map((personalSkills ?? []).map((o) => [o.skill_id, o.display_name])),
    [personalSkills]
  );
  const blockById = useMemo(() => {
    const draftSteps = draftState.draft?.steps ?? [];
    if (!draftSteps.some(isPersonalSkillStep)) return hostBlockById;
    const merged = new Map(hostBlockById);
    const option = personalSkills?.[0];
    for (const step of draftSteps) {
      if (!isPersonalSkillStep(step) || merged.has(step.block_id)) continue;
      merged.set(
        step.block_id,
        option
          ? { ...personalSkillAsBlock(option), id: step.block_id, display_name: "Your skill" }
          : {
              id: step.block_id,
              kind: "action",
              subtype: "personal_skill",
              display_name: "Your skill",
              description: null,
              parameter_schema: PERSONAL_SKILL_DEFAULT_SCHEMA,
            }
      );
    }
    return merged;
  }, [hostBlockById, draftState.draft, personalSkills]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: keyed on identity (any mutation replaces one of these two), not read inside the effect body
  useEffect(() => {
    setShowValidateClean(false);
  }, [draftState.draft, draftState.deliveryWebhookTargetUrls]);
  useEffect(() => {
    if (draftState.saveError) setShowValidateClean(false);
  }, [draftState.saveError]);

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      if (armedColumn !== null) {
        setArmedColumn(null);
        return;
      }
      if (confirmingDiscard) {
        setConfirmingDiscard(false);
        return;
      }
      if (selectedStepId !== null) {
        setSelectedStepId(null);
        return;
      }
      if (draftState.dirty) {
        setConfirmingDiscard(true);
        return;
      }
      onBack();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [armedColumn, confirmingDiscard, selectedStepId, draftState.dirty, onBack]);

  function handleViewChange(nextView: ComposerView) {
    setArmedColumn(null);
    setView(nextView);
  }

  function handleZoomIn() {
    setZoomPercent((z) => clampCanvasZoom(z + CANVAS_ZOOM_STEP));
  }

  function handleZoomOut() {
    setZoomPercent((z) => clampCanvasZoom(z - CANVAS_ZOOM_STEP));
  }

  function handleBack() {
    if (draftState.dirty) {
      setConfirmingDiscard(true);
      return;
    }
    onBack();
  }

  function handleConfirmDiscard() {
    draftState.discard();
    setConfirmingDiscard(false);
    onBack();
  }

  async function handleValidate() {
    const clean = await draftState.validate();
    if (clean) setShowValidateClean(true);
  }

  function handleArmColumn(column: BoardColumnId) {
    if (draftState.saving) return;
    setArmedAnchorStepId(selectedStepId);
    setArmedColumn((prev) => (prev === column ? null : column));
  }

  function handlePickBlock(block: AutomationBlockOut) {
    if (draftState.saving) return;
    draftState.insertStep(block, armedAnchorStepId);
    setArmedColumn(null);
  }

  function handlePickPersonalSkill(option: AutomationPersonalSkillOption) {
    if (draftState.saving) return;
    draftState.insertStep(personalSkillAsBlock(option), armedAnchorStepId, option.skill_id);
    setArmedColumn(null);
  }

  function handleDeleteStep(stepId: string) {
    draftState.deleteStep(stepId);
    setSelectedStepId(null);
    setArmedColumn(null);
    setArmedAnchorStepId((prev) => (prev === stepId ? null : prev));
  }

  // Accumulates confirm flags ACROSS retries within one continuous editing
  // session: the backend raises the
  // webhook-add/remove gate as two INDEPENDENT, sequentially-checked
  // ConflictErrors — confirming one can surface the OTHER on the very
  // next save, each with its own message the admin must actually see
  // before it's applied. Each click below resends the flag the CURRENT
  // banner named, merged with whatever earlier click(s) in this same
  // session already confirmed (each retry request is stateless — the
  // backend has no memory of a prior request, so a flag confirmed on
  // retry 1 must still be present on retry 2's body or the backend would
  // just 409 on it again). Reset whenever the draft object itself changes
  // identity (every successful save/discard/reload-after-conflict does
  // this; a plain failed retry does not — see `useAutomationDraft.save`),
  // so a closed-then-reopened composer, or any further edit after a
  // 409, starts confirming from a clean slate rather than replaying a
  // stale confirmation for a graph that no longer matches.
  const confirmedFlagsRef = useRef<Record<string, boolean>>({});
  // biome-ignore lint/correctness/useExhaustiveDependencies: draftState.draft is a RESET TRIGGER (any identity change means a save/discard/reload replaced it), never read inside the effect body — mirrors the showValidateClean reset effect above.
  useEffect(() => {
    confirmedFlagsRef.current = {};
  }, [draftState.draft]);

  const handleConfirmRetry = useCallback(() => {
    if (draftState.saveError?.kind !== "confirm_required") return;
    confirmedFlagsRef.current = {
      ...confirmedFlagsRef.current,
      [draftState.saveError.flag]: true,
    };
    void draftState.save(confirmedFlagsRef.current);
  }, [draftState]);

  // The host's current name (a rename changes it without refetching this detail).
  const displayTitle = title;
  const graphSource: AutomationOut =
    detailReady && draftState.draft
      ? {
          ...(detail as AutomationOut),
          steps: draftState.draft.steps,
          edges: draftState.draft.edges,
          paths: draftState.draft.paths,
        }
      : (detail ?? {
          // Minimal placeholder while the detail is still loading — the
          // Board/Canvas render nothing meaningful from this beyond an
          // empty graph, and neither is rendered until `detailReady` below.
          id: automationId,
          instance_id: automationId,
          blueprint_id: automationId,
          display_name: title,
          enabled: false,
          status: "disabled",
          created_at: "",
          updated_at: "",
          steps: initialSteps ?? [],
          edges: [],
          paths: [],
        });
  const boardPaths: ComposerPath[] = (graphSource.paths ?? []).map((p) => ({
    id: p.id,
    label: p.name,
    color: p.color,
  }));
  const graphIssues: GraphValidationIssue[] =
    draftState.saveError?.kind === "validation" ? draftState.saveError.issues : [];
  const standingIssues = draftState.standingIssues;
  const issueStepIds = new Set(
    [...graphIssues, ...standingIssues].filter((i) => i.step_id).map((i) => i.step_id as string)
  );
  const issueLabels = new Map<string, string>();
  for (const i of standingIssues) {
    if (i.step_id && !issueLabels.has(i.step_id)) issueLabels.set(i.step_id, i.message);
  }
  const unreachableStepIds = draftState.draft
    ? computeDraftFlags(draftState.draft).unreachableStepIds
    : new Set<string>();
  const selectedStep = selectedStepId
    ? (draftState.draft?.steps.find((s) => s.id === selectedStepId) ?? null)
    : null;
  const selectedStepIsNew =
    selectedStep !== null && !(detail?.steps ?? []).some((s) => s.id === selectedStep.id);
  const topPanelIssues = graphIssues.filter((i) => {
    if (!(selectedStepId && i.step_id === selectedStepId)) return true;
    const field = mapGraphIssueCodeToField(i.code);
    if (field === null) return true;
    if (!selectedStep) return true;
    return !fieldIsRenderedForStep(field, selectedStep.role, blockById.get(selectedStep.block_id));
  });
  const buildCountLabel = (automation: AutomationOut): string => {
    const steps = automation.steps ?? [];
    const triggers = steps.filter((s) => s.role === "trigger").length;
    const deliveries = steps.filter((s) => s.role === "delivery").length;
    const deliveryWord = deliveries === 1 ? "delivery" : "deliveries";
    return (
      `${steps.length} step${steps.length === 1 ? "" : "s"} · ` +
      `${triggers} trigger${triggers === 1 ? "" : "s"} · ` +
      `${deliveries} ${deliveryWord}`
    );
  };
  const scheduleBlocked = Object.entries(scheduleVerdicts).some(
    ([stepId, verdict]) =>
      (verdict === "invalid" || stepId === selectedStepId) &&
      draftState.draft?.steps.some((s) => s.id === stepId)
  );
  const composerStatus = statusForDirty(draftState.dirty);

  return (
    <AutomationComposerShell
      title={displayTitle}
      status={composerStatus}
      titleExtra={titleExtra}
      onRename={onRename}
      paths={boardPaths}
      countLabel={buildCountLabel(graphSource)}
      onBack={handleBack}
      backLabel={backLabel}
      dirty={draftState.dirty}
      saving={draftState.saving}
      onSave={() => void draftState.save()}
      saveBlockedReason={
        scheduleBlocked ? "Fix the schedule first: it is not valid or still being checked" : null
      }
      onValidate={() => void handleValidate()}
      validating={draftState.validating}
      view={view}
      onViewChange={handleViewChange}
      zoomPercent={view === "canvas" ? zoomPercent : undefined}
      onZoomIn={handleZoomIn}
      onZoomOut={handleZoomOut}
    >
      {confirmingDiscard ? (
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 10,
            padding: "11px 12px",
            border: "1px solid var(--color-composer-danger-border)",
            borderRadius: 0,
            background: "var(--color-composer-danger-wash-09)",
          }}
        >
          <span
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 11,
              color: "var(--color-composer-danger-text)",
            }}
          >
            Discard unsaved changes?
          </span>
          <div style={{ display: "flex", gap: 8 }}>
            <button
              type="button"
              onClick={() => setConfirmingDiscard(false)}
              style={{
                padding: "5px 10px",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                background: "none",
                fontFamily: "var(--font-composer-sans)",
                fontSize: 11,
                color: "var(--color-composer-text-secondary)",
                cursor: "pointer",
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleConfirmDiscard}
              style={{
                padding: "5px 10px",
                border: "none",
                borderRadius: 0,
                background: "var(--color-composer-danger)",
                fontFamily: "var(--font-composer-sans)",
                fontSize: 11,
                fontWeight: 600,
                color: "var(--color-composer-danger-ink)",
                cursor: "pointer",
              }}
            >
              Discard
            </button>
          </div>
        </div>
      ) : draftState.webhookSecrets[0] ? (
        <WebhookSecretReveal
          direction={draftState.webhookSecrets[0].direction}
          webhookUrl={draftState.webhookSecrets[0].url}
          webhookSecret={draftState.webhookSecrets[0].secret}
          webhookAuthType={draftState.webhookSecrets[0].authType}
          webhookSignatureHeader={draftState.webhookSecrets[0].signatureHeader}
          onDone={draftState.dismissWebhookSecret}
        />
      ) : detailReady && draftState.draft ? (
        <>
          {showValidateClean && (
            <div
              role="status"
              style={{
                padding: "11px 12px",
                border: "1px solid var(--color-composer-ok-border)",
                borderRadius: 0,
                background: "var(--color-composer-ok-wash-10)",
                fontFamily: "var(--font-composer-mono)",
                fontSize: 10,
                fontWeight: 600,
                letterSpacing: "0.04em",
                color: "var(--color-composer-ok)",
              }}
            >
              Validated — no issues found.
            </div>
          )}
          {draftState.saveError?.kind === "validation" && (
            <AutomationGraphIssuesPanel
              issues={topPanelIssues}
              steps={draftState.draft.steps}
              blockById={blockById}
              personalSkillNames={personalSkillNames}
            />
          )}
          {draftState.saveError?.kind === "confirm_required" && (
            <ComposerAlertBanner
              message={draftState.saveError.message}
              actions={[{ label: "Confirm and retry", onClick: handleConfirmRetry }]}
            />
          )}
          {draftState.saveError?.kind === "conflict" &&
            (confirmingReload ? (
              <ComposerAlertBanner
                message="Reloading discards your local changes. Continue?"
                actions={[
                  {
                    label: "Cancel",
                    onClick: () => setConfirmingReload(false),
                    variant: "neutral",
                  },
                  {
                    label: "Reload",
                    variant: "filled",
                    onClick: () => {
                      setConfirmingReload(false);
                      void draftState.reloadAfterConflict();
                    },
                  },
                ]}
              />
            ) : (
              <ComposerAlertBanner
                message="This automation changed elsewhere — your draft is out of date."
                actions={[{ label: "Reload", onClick: () => setConfirmingReload(true) }]}
              />
            ))}
          {draftState.saveError?.kind === "other" && (
            <div
              role="alert"
              style={{
                fontFamily: "var(--font-composer-mono)",
                fontSize: 10.5,
                color: "var(--color-composer-danger-text)",
              }}
            >
              {draftState.saveError.message}
            </div>
          )}
          <div style={{ display: "flex", flexWrap: "wrap", gap: 15, alignItems: "flex-start" }}>
            <div style={{ flex: "1 1 200px", minWidth: 0, maxWidth: "100%" }}>
              {view === "board" ? (
                <AutomationBoard
                  automation={graphSource}
                  blockById={blockById}
                  selectedStepId={selectedStepId}
                  onSelectStep={setSelectedStepId}
                  armedColumn={armedColumn}
                  onArmColumn={handleArmColumn}
                  issueStepIds={issueStepIds}
                  issueLabels={issueLabels}
                  personalSkillNames={personalSkillNames}
                  unreachableStepIds={unreachableStepIds}
                  frozen={draftState.saving}
                />
              ) : (
                <AutomationCanvas
                  automation={graphSource}
                  blockById={blockById}
                  selectedStepId={selectedStepId}
                  onSelectStep={setSelectedStepId}
                  issueStepIds={issueStepIds}
                  personalSkillNames={personalSkillNames}
                  unreachableStepIds={unreachableStepIds}
                  zoomPercent={zoomPercent}
                  pan={canvasPan}
                  onPanChange={setCanvasPan}
                />
              )}
            </div>
            {armedColumn ? (
              <AutomationBlockPicker
                column={armedColumn}
                blocksByColumn={blocksByColumn}
                onPick={handlePickBlock}
                onClose={() => setArmedColumn(null)}
                frozen={draftState.saving}
                personalSkills={personalSkills}
                onPickPersonalSkill={handlePickPersonalSkill}
              />
            ) : (
              selectedStep && (
                <AutomationStepConfigPanel
                  key={selectedStep.id}
                  step={selectedStep}
                  block={blockById.get(selectedStep.block_id)}
                  draftSteps={draftState.draft.steps}
                  draftEdges={draftState.draft.edges}
                  blockById={blockById}
                  paths={
                    selectedStep.role === "condition"
                      ? draftState.draft.paths.filter(
                          (p) => p.condition_step_id === selectedStep.id
                        )
                      : []
                  }
                  issues={graphIssues}
                  standingIssues={standingIssues}
                  personalSkillName={personalStepTitle(selectedStep, personalSkillNames)}
                  personalSkillNames={personalSkillNames}
                  onUpdateParams={draftState.updateStepParams}
                  previewSchedule={client.previewSchedule}
                  onScheduleValidityChange={(ok, invalid) =>
                    setScheduleVerdicts((prev) => {
                      const { [selectedStep.id]: current, ...rest } = prev;
                      const next = ok ? undefined : invalid ? "invalid" : "pending";
                      if (current === next) return prev;
                      return next ? { ...rest, [selectedStep.id]: next } : rest;
                    })
                  }
                  isNewStep={selectedStepIsNew}
                  toolApprovals={stepToolApprovals?.(selectedStep.id) ?? null}
                  deliveryWebhookTargetUrl={
                    draftState.deliveryWebhookTargetUrls[selectedStep.id] ?? ""
                  }
                  onChangeDeliveryWebhookTargetUrl={draftState.setStepDeliveryWebhookTargetUrl}
                  onUpdateOutputKey={draftState.updateStepOutputKey}
                  onUpdatePath={draftState.updatePath}
                  onSetEdgeOutcome={draftState.setEdgeOutcome}
                  onAddEdge={draftState.addEdge}
                  onRemoveEdge={draftState.removeEdge}
                  onDeleteStep={handleDeleteStep}
                  onSetStepContainer={draftState.setStepContainer}
                  containerChangeNotice={
                    draftState.containerChangeNotice?.stepId === selectedStep.id
                      ? draftState.containerChangeNotice
                      : null
                  }
                  onDismissContainerChangeNotice={draftState.clearContainerChangeNotice}
                  onRemovePath={draftState.removePath}
                  onAddFalsePath={draftState.addFalsePath}
                  onClose={() => setSelectedStepId(null)}
                  frozen={draftState.saving}
                />
              )
            )}
          </div>
        </>
      ) : (
        <div
          style={{
            fontSize: 12,
            color: "var(--color-composer-text-dim-2)",
            fontFamily: "var(--font-composer-mono)",
            padding: "8px 0",
          }}
        >
          {detailLoading ? "Loading…" : "Could not load this automation."}
        </div>
      )}
    </AutomationComposerShell>
  );
}
