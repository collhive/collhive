import type { CollHiveClient } from "@collhive/api-client";
import { pollAutomationRunUntilTerminal, useRunRedo } from "@collhive/chat-core";
import type {
  AutomationBlockOut,
  AutomationOut,
  AutomationRunOut,
  WebhookCredentialOut,
} from "@collhive/types";
import { ArrowLeft, Pencil } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { apiErrorMessage } from "../apiError";
import { chatButtonStyle, chatPillStyle } from "../chatControlStyles";
import { useAutomationToolApprovals } from "../useAutomationToolApprovals";
import AutomationNameEditor from "./AutomationNameEditor";
import AutomationParamsForm, { type AutomationParamsFormValue } from "./AutomationParamsForm";
import AutomationRunHistoryRow from "./AutomationRunHistoryRow";
import AutomationStepsSummary from "./AutomationStepsSummary";
import AutomationToolApprovals from "./AutomationToolApprovals";
import WebhookCredentialsSection from "./WebhookCredentialsSection";

interface Props {
  client: CollHiveClient;
  /** The blueprint/automation's own id (`AutomationOut.id`/`.blueprint_id`)
   * — works for either kind; see this component's own "isBlueprint"
   * resolution below. */
  automationId: string;
  onClose: () => void;
  onOpenThread: (conversationId: string) => void;
  /** "Edit" for a PRIVATE automation opens the real shared composer
   * (`AutomationGraphComposer`, via `AutomationsScreen`) — this component
   * only edits a blueprint instance's params inline (its graph is not
   * editable per-instance). */
  onEditPrivate: () => void;
  /** The automation was deleted — the caller navigates back to chat. */
  onDeleted: () => void;
  /** A "Run now" produced a new terminal run — the caller refetches
   * Deliveries/Running (this component already refetches its
   * OWN run-history list before calling this). */
  onRunSettled?: () => void;
  /** Whether the open Edit form holds changed values: the chat
   * panel asks "Discard changes?" before leaving while it does. */
  onDirtyChange?: (dirty: boolean) => void;
  /** Pause/Resume or a saved Edit changed this automation: the sidebar beside this screen is live, so the host refetches its Running rows. (Delete has `onDeleted`.) */
  onAutomationsChanged?: () => void;
}

/**
 * Instance detail:
 * status/Pause/Edit/Delete, a read-only Steps summary, and run history
 * with per-run "open thread ›" links.
 *
 * Works uniformly for the caller's own PRIVATE automation and their own
 * instance of a shared admin blueprint (both reachable from
 * `DeliveryThreadStrip`'s "view automation ›" bridge; only a blueprint
 * instance is reachable from the Workforce sidebar's Running row) —
 * `isBlueprint` is resolved once, from whether *automationId* appears in
 * `GET /api/automations/blueprints` (published-or-mine — the ONLY listing
 * that is true for a shared blueprint and false for a private one), and
 * gates which API surface Pause/Resume/Delete/Run/Edit-params use: the
 * instance-scoped `/blueprints/{id}/instance*` routes for a blueprint, the
 * general `/{id}` routes for a private automation — see ARCHITECTURE.md's
 * "Automations" section for why the two surfaces are not interchangeable
 * for MUTATIONS (a private automation is guarded off the instance-scoped
 * surface server-side, `_require_shared_blueprint`) even though this
 * component's READS (`getAutomation`/`listAutomationRuns`) work
 * identically for either.
 */
export default function AutomationInstanceScreen({
  client,
  automationId,
  onClose,
  onOpenThread,
  onEditPrivate,
  onDeleted,
  onRunSettled,
  onDirtyChange,
  onAutomationsChanged,
}: Props) {
  const [automation, setAutomation] = useState<AutomationOut | null>(null);
  const [runs, setRuns] = useState<AutomationRunOut[]>([]);
  const [blockById, setBlockById] = useState<Map<string, AutomationBlockOut>>(new Map());
  // The owner's personal-skill names, for an own automation's
  // personal-skill steps (the steps carry only the skill id).
  const [personalSkillNames, setPersonalSkillNames] = useState<Map<string, string>>(new Map());
  const [isBlueprint, setIsBlueprint] = useState<boolean | null>(null);
  // A step may write once its tools are approved here - an own automation's by its
  // owner, and an admin blueprint's by each enabler for their own instance.
  const approvals = useAutomationToolApprovals(client, automation, isBlueprint !== null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [toggling, setToggling] = useState(false);
  const [running, setRunning] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [editingParams, setEditingParams] = useState(false);
  const [savingParams, setSavingParams] = useState(false);
  const [paramsError, setParamsError] = useState<string | null>(null);
  const [paramsDirty, setParamsDirty] = useState(false);
  const holdsUnsaved = editingParams && paramsDirty;
  // biome-ignore lint/correctness/useExhaustiveDependencies: the callback is the host's; only a change of the flag is reported
  useEffect(() => {
    onDirtyChange?.(holdsUnsaved);
  }, [holdsUnsaved]);
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs on unmount only
  useEffect(() => () => onDirtyChange?.(false), []);
  const [actionError, setActionError] = useState<string | null>(null);
  const [renaming, setRenaming] = useState(false);

  // Neither the initial load nor "Run now"'s poll may
  // touch state (or call onRunSettled) after this screen has unmounted —
  // e.g. the user hits "← Back to chat" while a 30s poll is still
  // in flight. `isMountedRef` guards every setState below that;
  // `runPollAbortRef` additionally lets the poll itself STOP early rather
  // than continuing to hit the network in the background for up to 30s
  // after nobody is listening.
  const isMountedRef = useRef(true);
  const runPollAbortRef = useRef<AbortController | null>(null);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      runPollAbortRef.current?.abort();
    };
  }, []);

  // The run log is created by the automation's FIRST run, so a
  // settled run (or a Retry/Continue) re-reads the automation and takes only its
  // run log id - the rest of the state may hold unsaved edits.
  const isBlueprintRef = useRef<boolean | null>(null);
  isBlueprintRef.current = isBlueprint;
  const refreshRunLog = useCallback(async () => {
    const blueprint = isBlueprintRef.current;
    if (blueprint === null) return;
    try {
      const fresh = blueprint
        ? await client.getInstance(automationId)
        : await client.getAutomation(automationId);
      if (!isMountedRef.current) return;
      const id = fresh.run_log_conversation_id ?? null;
      setAutomation((prev) =>
        prev && (prev.run_log_conversation_id ?? null) !== id
          ? { ...prev, run_log_conversation_id: id }
          : prev
      );
    } catch {
      // the link just appears on the next open
    }
  }, [client, automationId]);

  // ↻ Retry / Continue of a failed run — a new, linked run; the
  // history refetches once it settles.
  const {
    redo,
    redoing,
    error: redoError,
  } = useRunRedo(client, () => {
    void client
      .listAutomationRuns(automationId)
      .then((fresh) => {
        if (isMountedRef.current) setRuns(fresh);
      })
      .catch(() => {});
    void refreshRunLog();
    onRunSettled?.();
  });

  const loadAll = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      // `isBlueprint` must be resolved BEFORE fetching the automation's
      // own detail (not merely in parallel with it): the general
      // `getAutomation` 404s any enabler of a SHARED blueprint outright
      // (it 404s a shared blueprint's caller for every enabler — see
      // `backend.services.automation_blueprints.get_instance`'s own
      // docstring for why) — an e2e spec covers this (it once broke the screen).
      const [runsResult, blueprints, actionBlocks, triggerBlocks, deliveryBlocks] =
        await Promise.all([
          client.listAutomationRuns(automationId),
          client.listBlueprints(),
          client.listAutomationBlocks("action"),
          client.listAutomationBlocks("trigger"),
          client.listAutomationBlocks("delivery"),
        ]);
      const isBlueprintResolved = blueprints.some((b) => b.id === automationId);
      const automationResult = isBlueprintResolved
        ? await client.getInstance(automationId)
        : await client.getAutomation(automationId);
      let skillNames = new Map<string, string>();
      if (!isBlueprintResolved && automationResult.persona_id) {
        try {
          const options = await client.listAutomationPersonalSkills(automationId);
          skillNames = new Map(options.map((o) => [o.skill_id, o.display_name]));
        } catch {
          // names are decoration — a step then reads "Your skill"
        }
      }
      if (!isMountedRef.current) return;
      setPersonalSkillNames(skillNames);
      setAutomation(automationResult);
      setRuns(runsResult);
      setIsBlueprint(isBlueprintResolved);
      const map = new Map<string, AutomationBlockOut>();
      for (const b of [...actionBlocks, ...triggerBlocks, ...deliveryBlocks]) {
        map.set(b.id, b);
      }
      setBlockById(map);
    } catch (e) {
      if (isMountedRef.current) setLoadError(apiErrorMessage(e, "Failed to load this automation."));
    } finally {
      if (isMountedRef.current) setLoading(false);
    }
  }, [client, automationId]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  // Escape backs out one level at a time (mirrors
  // AutomationsScreen.tsx's own Escape guard): cancels an open confirm or
  // the inline edit-params form first (when it is untouched; a changed one asks
  // before it goes), only closing the whole screen when nothing is open.
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      if (confirmingDelete) {
        setConfirmingDelete(false);
        return;
      }
      if (editingParams && !paramsDirty) {
        setEditingParams(false);
        setParamsError(null);
        return;
      }
      // Nothing open, or an Edit form with changed values: leave
      // through the host's guard, which asks "Discard changes?" for the latter.
      onClose();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [confirmingDelete, editingParams, paramsDirty, onClose]);

  async function handleTogglePause() {
    if (!automation || isBlueprint === null) return;
    setToggling(true);
    setActionError(null);
    try {
      const nextEnabled = !automation.enabled;
      const updated = isBlueprint
        ? await client.updateInstance(automationId, { enabled: nextEnabled })
        : await client.updateAutomation(automationId, { enabled: nextEnabled });
      setAutomation(updated);
      onAutomationsChanged?.();
    } catch (e) {
      setActionError(apiErrorMessage(e, "Failed to update this automation."));
    } finally {
      setToggling(false);
    }
  }

  // The employee's own name for this automation — on their instance row
  // for an admin blueprint (the shared blueprint keeps its name), on the automation
  // itself for their own. Optimistic like a conversation rename: rolled back
  // when the server refuses, and the error rethrown for the inline editor to show.
  async function handleRename(name: string) {
    if (!automation || isBlueprint === null) return;
    const previous = automation.display_name;
    setAutomation((a) => (a ? { ...a, display_name: name } : a));
    try {
      const updated = isBlueprint
        ? await client.updateInstance(automationId, { display_name: name })
        : await client.updateAutomation(automationId, { display_name: name });
      setAutomation(updated);
      onAutomationsChanged?.();
    } catch (e) {
      setAutomation((a) => (a ? { ...a, display_name: previous } : a));
      throw e;
    }
  }

  // Drop the employee's own name so the shared one (and any later admin
  // rename of it) shows again. Optimistic like the rename: the action disappears at once
  // and comes back, with the reason, if the server refuses.
  async function handleUseSharedName() {
    if (!automation || isBlueprint === null || !automation.display_name_overridden) return;
    const previous = automation;
    setActionError(null);
    setAutomation((a) => (a ? { ...a, display_name_overridden: false } : a));
    try {
      const updated = await client.updateInstance(automationId, { display_name: null });
      setAutomation(updated);
      onAutomationsChanged?.();
    } catch (e) {
      setAutomation(previous);
      setActionError(apiErrorMessage(e, "Failed to restore the shared name."));
    }
  }

  async function handleResumeFromError() {
    if (isBlueprint === null) return;
    setToggling(true);
    setActionError(null);
    try {
      const updated = isBlueprint
        ? await client.resumeInstance(automationId)
        : await client.resumeAutomation(automationId);
      setAutomation(updated);
      onAutomationsChanged?.();
    } catch (e) {
      setActionError(apiErrorMessage(e, "Failed to resume this automation."));
    } finally {
      setToggling(false);
    }
  }

  async function handleRunNow() {
    if (isBlueprint === null) return;
    setRunning(true);
    setActionError(null);
    const startedAfter = new Date().toISOString();
    const controller = new AbortController();
    runPollAbortRef.current = controller;
    try {
      if (isBlueprint) {
        await client.runInstance(automationId);
      } else {
        await client.runAutomation(automationId);
      }
      // Wait for the run to actually settle before refetching
      // history/Deliveries; a 202 Accepted only confirms it started.
      // `signal` lets this stop early on unmount
      // rather than polling the network for up to 30s after nobody is
      // listening; `isMountedRef` below additionally guards against
      // touching state in the (structurally impossible, but defensive)
      // case the poll still resolves `true` after unmount.
      const settled = await pollAutomationRunUntilTerminal(client, automationId, startedAfter, {
        signal: controller.signal,
      });
      if (!isMountedRef.current) return;
      if (settled) {
        const runsResult = await client.listAutomationRuns(automationId);
        if (!isMountedRef.current) return;
        setRuns(runsResult);
        await refreshRunLog();
        onRunSettled?.();
      }
    } catch (e) {
      if (isMountedRef.current)
        setActionError(apiErrorMessage(e, "Failed to run this automation."));
    } finally {
      if (isMountedRef.current) setRunning(false);
    }
  }

  async function handleDelete() {
    if (isBlueprint === null) return;
    setDeleting(true);
    setActionError(null);
    try {
      if (isBlueprint) {
        await client.deleteInstance(automationId);
      } else {
        await client.deleteAutomation(automationId);
      }
      onDeleted();
    } catch (e) {
      setActionError(apiErrorMessage(e, "Failed to delete this automation."));
      setDeleting(false);
    }
  }

  async function handleEditParamsSubmit(value: AutomationParamsFormValue) {
    if (isBlueprint === null) return;
    setSavingParams(true);
    setParamsError(null);
    try {
      let updated: AutomationOut;
      if (isBlueprint) {
        updated = await client.updateInstance(automationId, {
          params: value.params,
          schedule: value.schedule ?? undefined,
        });
      } else {
        // The only one of the six action handlers
        // that had no isBlueprint fork — unreachable today only because
        // handleEditClick routes a private automation to onEditPrivate()
        // first (see below), never here; kept correct anyway so a future
        // change to that routing can't silently 404 a private
        // automation's save. AutomationUpdate.action_params is a FLAT
        // dict for the single action step (the pre-existing MVP shape),
        // unlike InstanceUpdateRequest.params's step-id-keyed map — pick
        // the one step's params out of the form's map.
        const actionParams = Object.values(value.params)[0] ?? {};
        updated = await client.updateAutomation(automationId, {
          action_params: actionParams,
          schedule: value.schedule ?? undefined,
        });
      }
      setAutomation(updated);
      setEditingParams(false);
      // Changing what a step is told to do ends its tool approvals.
      if (isBlueprint) void approvals.refresh(updated, false);
      onAutomationsChanged?.();
    } catch (e) {
      setParamsError(apiErrorMessage(e, "Failed to save these changes."));
    } finally {
      setSavingParams(false);
    }
  }

  function handleEditClick() {
    if (isBlueprint) {
      setEditingParams(true);
    } else {
      onEditPrivate();
    }
  }

  // Rotates ONE webhook-trigger credential,
  // through the instance-scoped route for a blueprint instance or the
  // private route for a private automation — the same `isBlueprint` fork
  // every other mutating action on this screen already uses. Stores a
  // SECRET-STRIPPED copy of the response on `automation` (this screen's
  // own state is long-lived — a "Run now"/param edit elsewhere on this
  // screen re-renders it, and the plaintext secret must not survive that);
  // `WebhookCredentialsSection` gets the RAW response back instead, and
  // reveals the rotated entry's secret itself, once, in its own local
  // state.
  async function handleRotateWebhook(rotateToken: string): Promise<WebhookCredentialOut[]> {
    if (isBlueprint === null) return [];
    const updated = isBlueprint
      ? await client.rotateInstanceWebhookSecret(automationId, rotateToken)
      : await client.rotateWebhookSecret(automationId, rotateToken);
    setAutomation({
      ...updated,
      webhooks: (updated.webhooks ?? []).map((w) => ({ ...w, secret: null })),
    });
    return updated.webhooks ?? [];
  }

  if (loading) {
    return (
      <div style={{ padding: 20, fontSize: 12, color: "var(--color-text-secondary)" }}>
        Loading…
      </div>
    );
  }

  if (loadError || !automation) {
    return (
      <div style={{ padding: 20, display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ fontSize: 12, color: "var(--color-error)" }} role="alert">
          {loadError ?? "This automation could not be found."}
        </div>
        <button type="button" onClick={onClose} style={{ fontSize: 11, cursor: "pointer" }}>
          <ArrowLeft
            size={12}
            aria-hidden="true"
            style={{ verticalAlign: "-2px", marginRight: 4 }}
          />
          Back to chat
        </button>
      </div>
    );
  }

  // An own automation whose persona the owner can no
  // longer reach is dormant — runs/resume are refused naming the persona.
  const dormant = automation.persona_reachable === false;
  const dormantLabel = `Paused: can't reach ${automation.persona_name ?? "its persona"}`;
  const isActive = automation.enabled && automation.status === "active";
  const isError = automation.status === "error";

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
      </div>

      <div style={{ flex: 1, overflowY: "auto", padding: "32px 24px" }}>
        <div
          style={{
            maxWidth: 880,
            margin: "0 auto",
            display: "flex",
            flexDirection: "column",
            gap: 20,
          }}
        >
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              {renaming ? (
                <div style={{ flex: "1 1 240px", minWidth: 0 }}>
                  <AutomationNameEditor
                    initialName={automation.display_name}
                    fontSize={18}
                    onSave={async (name) => {
                      await handleRename(name);
                      setRenaming(false);
                    }}
                    onCancel={() => setRenaming(false)}
                  />
                </div>
              ) : (
                <>
                  <span
                    data-testid="automation-name"
                    style={{
                      fontSize: 20,
                      fontWeight: 600,
                      letterSpacing: "-0.01em",
                      color: "var(--color-text-primary)",
                    }}
                  >
                    {automation.display_name}
                  </span>
                  <button
                    type="button"
                    aria-label="Rename automation"
                    onClick={() => setRenaming(true)}
                    style={{
                      background: "none",
                      border: "none",
                      padding: 2,
                      cursor: "pointer",
                      display: "flex",
                      color: "var(--color-text-secondary)",
                    }}
                  >
                    <Pencil size={14} strokeWidth={1.8} aria-hidden="true" />
                  </button>
                  {isBlueprint && automation.display_name_overridden && (
                    <button
                      type="button"
                      data-testid="automation-use-shared-name"
                      onClick={() => void handleUseSharedName()}
                      style={chatButtonStyle("ghost", { small: true })}
                    >
                      Use the shared name
                    </button>
                  )}
                </>
              )}
              <span
                data-testid="automation-status-pill"
                style={{
                  ...chatPillStyle(isActive ? "success" : isError ? "error" : "muted"),
                  textTransform: "lowercase",
                }}
              >
                {isActive ? "active" : automation.status}
              </span>
              <span style={{ flex: 1 }} />
              {isError ? (
                <button
                  type="button"
                  data-testid="automation-resume-button"
                  onClick={() => void handleResumeFromError()}
                  disabled={toggling || dormant}
                  title={dormant ? dormantLabel : undefined}
                  style={chatButtonStyle("secondary", { small: true })}
                >
                  Resume
                </button>
              ) : (
                <button
                  type="button"
                  data-testid="automation-pause-button"
                  onClick={() => void handleTogglePause()}
                  disabled={toggling || (dormant && !automation.enabled)}
                  title={dormant && !automation.enabled ? dormantLabel : undefined}
                  style={chatButtonStyle("secondary", { small: true })}
                >
                  {automation.enabled ? "Pause" : "Resume"}
                </button>
              )}
              <button
                type="button"
                data-testid="automation-run-now-button"
                onClick={() => void handleRunNow()}
                disabled={running || dormant}
                title={dormant ? dormantLabel : undefined}
                style={chatButtonStyle("secondary", { small: true })}
              >
                {running ? "Running…" : "Run now"}
              </button>
              <button
                type="button"
                data-testid="automation-edit-button"
                onClick={handleEditClick}
                style={chatButtonStyle("secondary", { small: true })}
              >
                Edit
              </button>
              {confirmingDelete ? (
                <>
                  <span style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>
                    delete? this cannot be undone
                  </span>
                  <button
                    type="button"
                    data-testid="automation-delete-confirm"
                    onClick={() => void handleDelete()}
                    disabled={deleting}
                    style={chatButtonStyle("danger", { small: true })}
                  >
                    {deleting ? "Deleting…" : "Confirm delete"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmingDelete(false)}
                    style={chatButtonStyle("secondary", { small: true })}
                  >
                    Cancel
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  data-testid="automation-delete-button"
                  onClick={() => setConfirmingDelete(true)}
                  style={chatButtonStyle("danger", { small: true })}
                >
                  Delete
                </button>
              )}
            </div>
            {automation.persona_name && (
              <div
                data-testid="automation-persona-line"
                style={{
                  marginTop: 8,
                  fontSize: 11,
                  color: dormant ? "var(--color-attention)" : "var(--color-text-secondary)",
                  lineHeight: 1.5,
                }}
              >
                {dormant ? dormantLabel : `Runs as ${automation.persona_name}`}
              </div>
            )}
            {isBlueprint && (
              <div
                style={{
                  marginTop: 8,
                  fontSize: 11,
                  color: "var(--color-text-secondary)",
                  lineHeight: 1.5,
                }}
              >
                Your instance of an admin blueprint — your schedule, your params, runs as you.
              </div>
            )}
            {actionError && (
              <div style={{ marginTop: 6, fontSize: 11, color: "var(--color-error)" }} role="alert">
                {actionError}
              </div>
            )}
          </div>

          {editingParams ? (
            <AutomationParamsForm
              steps={automation.steps ?? []}
              blockById={blockById}
              submitLabel="Save"
              submitting={savingParams}
              error={paramsError}
              onSubmit={(value) => void handleEditParamsSubmit(value)}
              previewSchedule={client.previewSchedule}
              onDirtyChange={setParamsDirty}
              onCancel={() => {
                setEditingParams(false);
                setParamsError(null);
              }}
            />
          ) : (
            <div>
              <div
                style={{
                  fontSize: 11,
                  fontWeight: 600,
                  letterSpacing: "0.06em",
                  color: "var(--color-text-secondary)",
                  textTransform: "uppercase",
                  marginBottom: 8,
                }}
              >
                Steps
              </div>
              <AutomationToolApprovals approvals={approvals} showEntries />
              <AutomationStepsSummary
                steps={automation.steps ?? []}
                blockById={blockById}
                personalSkillNames={personalSkillNames}
              />
            </div>
          )}

          <WebhookCredentialsSection
            webhooks={automation.webhooks ?? []}
            onRotate={handleRotateWebhook}
          />

          <div>
            <div
              style={{
                display: "flex",
                alignItems: "baseline",
                justifyContent: "space-between",
                gap: 8,
                marginBottom: 8,
              }}
            >
              <div
                style={{
                  fontSize: 11,
                  fontWeight: 600,
                  letterSpacing: "0.06em",
                  color: "var(--color-text-secondary)",
                  textTransform: "uppercase",
                }}
              >
                Recent runs
              </div>
              {/* The run log is the automation's read-only monitoring
                  conversation; the link shows only once one exists. onOpenThread is
                  the caller's guarded open (the leave guard). */}
              {automation.run_log_conversation_id != null && (
                <button
                  type="button"
                  data-testid="view-run-log"
                  onClick={() => onOpenThread(automation.run_log_conversation_id as string)}
                  style={{
                    background: "none",
                    border: "none",
                    padding: 0,
                    cursor: "pointer",
                    fontSize: 12,
                    fontFamily: "inherit",
                    color: "var(--color-accent-text)",
                    textDecoration: "underline",
                  }}
                >
                  View run log
                </button>
              )}
            </div>
            {runs.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>
                This automation hasn't run yet.
              </div>
            ) : (
              <div
                data-testid="automation-run-history"
                style={{
                  border: "1px solid var(--color-border-dark)",
                  overflow: "hidden",
                }}
              >
                {runs.map((run) => (
                  <AutomationRunHistoryRow
                    key={run.id}
                    run={run}
                    onOpenThread={onOpenThread}
                    onRetry={(r) => void redo(automationId, r.id, "retry")}
                    onContinue={(r) => void redo(automationId, r.id, "continue")}
                    redoDisabled={running || redoing}
                  />
                ))}
              </div>
            )}
            {redoError && (
              <div
                role="alert"
                data-testid="run-redo-error"
                style={{ marginTop: 8, fontSize: 12, color: "var(--color-error)" }}
              >
                {redoError}
              </div>
            )}
            <div
              style={{
                marginTop: 8,
                fontSize: 12,
                color: "var(--color-text-secondary)",
                lineHeight: 1.5,
              }}
            >
              Each run delivers into your Deliveries in the sidebar — "open thread" takes you to
              that day's messages.
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
