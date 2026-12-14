/**
 * The composer's client-side draft graph ("the picker +
 * the draft: SPEC"). This is where the composer starts
 * *editing*: `AutomationsScreen` renders the FETCHED detail until an
 * automation is opened for edit, at which point this hook seeds a local
 * `{steps, edges, paths}` draft from it — every insertion (the block
 * picker) mutates ONLY this draft, never the server, until `save()` is
 * called (`PUT /{id}/graph`).
 *
 * Re-initialization is keyed on `automationId`, not on every `automation`
 * object change: `AutomationsScreen`'s composer shell never re-fetches (or
 * otherwise mutates) the open automation's detail while it's open except
 * via THIS hook's own save/reload flows (toggle/rotate/run are index-view-
 * only actions, unreachable while the composer is open) — so re-seeding
 * only on an id change is what stops a stray re-render from clobbering an
 * in-progress edit, while still guaranteeing a freshly opened automation
 * always starts from a clean, unedited draft.
 */

import { ApiError, AutomationGraphValidationError } from "@collhive/api-client";
import { newId } from "@collhive/chat-core";
import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationGraphSave,
  AutomationOut,
  AutomationPathOut,
  AutomationStepOut,
  GraphEdgeIn,
  GraphPathIn,
  GraphStepIn,
  GraphValidateResponse,
  GraphValidationIssue,
} from "@collhive/types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  buildFalsePath,
  computeFanInEligibility,
  computeInsertionEdge,
  computeNextPosition,
  deriveBoardColumn,
  outputKeyError,
  PERSONAL_SKILL_DELETED_MESSAGE,
  STANDING_STEP_ISSUE_CODES,
  seedConditionPaths,
  spliceStepDeletion,
} from "./automationBoardLogic";
import type { SchedulePreviewFn } from "./useSchedulePreview";

export interface DraftGraph {
  steps: AutomationStepOut[];
  edges: AutomationEdgeOut[];
  paths: AutomationPathOut[];
}

/**
 * The one-time webhook-secret reveal from a Save response — from a graph
 * save that adds a webhook TRIGGER (`direction: "inbound"`) or a webhook
 * DELIVERY (`direction: "outbound"`). A single save can mint BOTH in one response
 * (a NEW webhook-trigger step and a NEW delivery/webhook step in the same
 * PUT) — see `webhookSecrets` below for why this is a QUEUE, not a single
 * value, mirroring `AutomationsScreen`'s own compose-time `revealQueue`.
 */
export interface DraftWebhookSecretReveal {
  direction: "inbound" | "outbound";
  url: string;
  secret: string;
  authType: string | null;
  signatureHeader: string | null;
}

export type DraftSaveError =
  | { kind: "validation"; issues: GraphValidationIssue[] }
  | { kind: "conflict" }
  /**
   * The admin blueprint composer's own 409:
   * `save_blueprint_graph` refuses a save that adds/removes a
   * `trigger/webhook` step while live instances exist unless the request
   * explicitly confirms it (`BlueprintGraphSave.confirm_trigger_webhook_
   * addition`/`_removal`) — never reachable for the employee's own
   * automation (a private automation has at most one instance, its own,
   * so this gate never fires there), but rendered generically here so the
   * ONE shared hook covers both composers.
   *
   * `flag` is the EXACT single confirm field this 409 is asking for
   * (`confirm_trigger_webhook_addition` | `confirm_trigger_webhook_
   * removal`) — read off the backend's structured `ConflictError.detail`
   * (the classifier used to
   * substring-match the human-readable `message`, unpinned by any test;
   * a rephrase would have silently fallen through to `conflict`, whose
   * only action is a destructive Reload). The caller resends ONLY the
   * named flag — the backend raises these as two
   * independent, sequentially-checked gates, so confirming one can
   * surface the OTHER on the very next save; a caller resending both
   * unconditionally would silently confirm a consequence the admin was
   * never shown.
   */
  | { kind: "confirm_required"; message: string; flag: string }
  | { kind: "other"; message: string };

/**
 * The exact surface `useAutomationDraft` needs from its caller's client —
 * narrowed from the full `CollHiveClient` so the SAME hook drives both the employee composer
 * (`AutomationsScreen` passes the real `CollHiveClient` — its
 * `saveAutomationGraph`/`validateAutomationGraph`/`getAutomation` already
 * satisfy this structurally, no call-site change needed) and the admin
 * blueprint composer (a small adapter mapping to `client.admin.
 * {save,validate}BlueprintGraph`/`getBlueprint`, converting the admin's
 * leaner `BlueprintAdminDetail` to this hook's `AutomationOut` shape — see
 * `apps/admin`'s blueprint adapter). `extra` carries the admin-only confirm
 * flags on a retry after a `confirm_required` error; the employee's own
 * `saveAutomationGraph` has no such parameter and simply ignores it (JS
 * drops extra call args; TS's own function-subtyping rule is what makes a
 * 2-arg method assignable to this 3-arg field in the first place).
 */
export interface AutomationDraftClient {
  saveAutomationGraph: (
    id: string,
    body: AutomationGraphSave,
    extra?: Record<string, boolean>
  ) => Promise<AutomationOut>;
  validateAutomationGraph: (
    id: string,
    body: AutomationGraphSave
  ) => Promise<GraphValidateResponse>;
  getAutomation: (id: string) => Promise<AutomationOut>;
  /** The schedule editor's live preview; a client without it shows no preview and blocks nothing. */
  previewSchedule?: SchedulePreviewFn;
}

interface UseAutomationDraftArgs {
  client: AutomationDraftClient;
  /** The currently-open automation's id, or null when nothing is open. */
  automationId: string | null;
  /** The fetched server-truth detail for `automationId` (the `getAutomation` fetch) — null while loading/not open. */
  automation: AutomationOut | null;
  /**
   * Called whenever this hook obtains a fresh server-truth `AutomationOut`
   * of its own accord (a successful save, or a reload-after-conflict) — so
   * the caller can update whatever `AutomationOut` it's holding onto
   * (`AutomationsScreen`'s `openAutomationDetail`/`automations` list state)
   * to match. Never called for the initial seed (the caller already has
   * that copy — it's what was passed in as `automation`).
   */
  onServerAutomationChanged?: (updated: AutomationOut) => void;
}

export interface UseAutomationDraftResult {
  /** null until an automation has been opened and its detail has arrived. */
  draft: DraftGraph | null;
  /** True once the draft has diverged from the last-loaded/last-saved server state. */
  dirty: boolean;
  /**
   * Appends a new draft step for `block`, wired per the insertion rule, seeding the default outcome paths for a condition. No-op if the draft isn't ready yet.
   * `personalSkillId` makes it a personal-skill step: `block` is the generic personal-skill block and the skill is named by the step.
   */
  insertStep: (
    block: AutomationBlockOut,
    selectedStepId: string | null,
    personalSkillId?: string | null
  ) => void;
  /**
   * Step-scoped problems that stand on a STORED step, with no save attempt behind them: a personal skill that was deleted (derived from the draft, so removing the step clears it at once) and the persona-scoped refusals the validate endpoint reports for a stored step (`skill_not_offered_by_persona`...), fetched once per loaded version of an own automation. Drives the card issue marker and the step panel's message.
   */
  standingIssues: GraphValidationIssue[];
  /**
   * Merges `params` into the given step's own `params` (the
   * config panel's generic + special-cased field edits). A no-op while a
   * save is in flight (save-in-flight freeze) or if the draft/step doesn't exist.
   */
  updateStepParams: (stepId: string, params: Record<string, unknown>) => void;
  /**
   * Sets a NEW draft step's outbound delivery-webhook target URL — routed to the save payload's
   * `GraphStepIn.delivery_webhook.target_url`, NEVER into `params` (the
   * backend's SSRF validation + sidecar mint read this field specifically).
   * Only meaningful for a step whose id is absent from the server-truth
   * automation this draft was seeded from (a NEW step) — the caller
   * (`AutomationStepConfigPanel`) only renders the field in that case; an
   * EXISTING delivery/webhook step's sidecar has no rotation endpoint yet
   * and is never touched by this. Same save-in-flight freeze as `updateStepParams`.
   */
  setStepDeliveryWebhookTargetUrl: (stepId: string, targetUrl: string) => void;
  /** The pending `{stepId: targetUrl}` map `setStepDeliveryWebhookTargetUrl` writes to — read by `AutomationStepConfigPanel` to keep the field controlled. */
  deliveryWebhookTargetUrls: Record<string, string>;
  /** Sets (or clears, via `null`) a step's `output_key`. Same save-in-flight freeze as `updateStepParams`. */
  updateStepOutputKey: (stepId: string, outputKey: string | null) => void;
  /** Merges `name`/`color` into an existing path row — rename/recolor only, never a structural op. Same save-in-flight freeze. */
  updatePath: (pathId: string, updates: { name?: string; color?: string }) => void;
  /**
   * Sets (or clears, via `null`) a specific edge's `outcome_key` (the
   * branch editor). Matched by the edge's own `id`. Same save-in-flight
   * freeze. Mirrors `addEdge`'s "never produce a `duplicate_edge`" contract: if the resulting `(from_step_id,
   * to_step_id, outcomeKey)` triple already matches another live edge, the
   * MOVED edge (this one, matched by `id`) is dropped — merged into the
   * existing row — rather than shipping a second, indistinguishable copy.
   */
  setEdgeOutcome: (edge: AutomationEdgeOut, outcomeKey: string | null) => void;
  /** Adds a new PLAIN draft edge (`outcome_key: null`) from `fromId` to `toId` (the fan-in editor). No-op if the exact edge already exists (never produces a `duplicate_edge`). Same save-in-flight freeze. */
  addEdge: (fromId: string, toId: string) => void;
  /** Removes a specific edge, matched by its own `id`. Same save-in-flight freeze. */
  removeEdge: (edge: AutomationEdgeOut) => void;
  /** Splice-on-delete — see `spliceStepDeletion`. Same save-in-flight freeze. */
  deleteStep: (stepId: string) => void;
  /**
   * Sets (or clears, via `null`) a step's `container_step_id` (the
   * container-assignment select). Any edge the
   * fan-in eligibility rule no longer permits after the move is dropped —
   * surfaced via `containerChangeNotice` below, never silently. Same save-in-flight
   * freeze.
   */
  setStepContainer: (stepId: string, containerId: string | null) => void;
  /** Removes an outcome path ("remove the no branch") and its exclusively-labelled edges. Same save-in-flight freeze. */
  removePath: (pathId: string) => void;
  /** Restores a condition's when='false' path ("add an outcome"). No-op if one already exists. Same save-in-flight freeze. */
  addFalsePath: (conditionStepId: string) => void;
  /** The step id moved and edges dropped by the MOST RECENT `setStepContainer` call, or null. Cleared by every other draft mutation and by `clearContainerChangeNotice`. */
  containerChangeNotice: { stepId: string; droppedEdges: AutomationEdgeOut[] } | null;
  clearContainerChangeNotice: () => void;
  saving: boolean;
  saveError: DraftSaveError | null;
  /**
   * `extra` re-sends the admin-only confirm flags after a `confirm_required`
   * error — e.g. `save({ confirm_trigger_webhook_addition: true })`. Omitted
   * (or ignored, by the employee's own client) for every other save.
   */
  save: (extra?: Record<string, boolean>) => Promise<void>;
  /**
   * Runs the draft through the read-only Validate endpoint
   * — the SAME `_compute_full_graph_issues` pipeline the save's pre-write
   * checks run, but nothing is written. Any issues found are surfaced via
   * `saveError` (`kind: "validation"`) — the EXACT SAME channel a failed
   * Save populates, so the composer's existing issue-pinning machinery
   * (cards/fields/panel list) renders them with zero new display logic,
   * and a subsequent Save can never show a stale validate result alongside
   * its own (whichever wrote `saveError` last wins). Resolves to `true`
   * when the payload is currently clean (no issues, no error) and `false`
   * otherwise — the caller uses this to show a transient confirmation.
   *
   * Staleness guard: the draft the request payload
   * described is captured up front and compared, on resolution, against
   * `draftRef.current` — the live draft at the moment the response lands.
   * A mismatch (a further edit, a save, a discard, a conflict reload — any
   * of which replace the draft object) means this result no longer
   * describes "the current draft", so it's dropped SILENTLY: `saveError`
   * is left untouched and this resolves `false` (never surfaced as a
   * false "no issues found" confirmation). This is defense-in-depth
   * alongside the toolbar's own symmetric `saving`/`validating` freezes —
   * either one alone closes the reproduced races, but only the guard also
   * covers a mid-validate discard/reload, which no button freeze can.
   */
  validate: () => Promise<boolean>;
  /** True while a `validate()` call is in flight — freezes the Validate button (mirrors `saving`'s freeze of Save). */
  validating: boolean;
  /** Drops all pending edits, reverting the draft to the last-known server state. */
  discard: () => void;
  /** For the 409 path: re-fetches the automation and resets the draft to it, clearing dirty/saveError. */
  reloadAfterConflict: () => Promise<void>;
  /**
   * The pending one-time webhook-secret reveal(s) from the most recent
   * Save — a QUEUE because one save can mint
   * BOTH an inbound trigger-webhook AND an outbound delivery-webhook
   * sidecar at once. Render `webhookSecrets[0]`; `dismissWebhookSecret`
   * advances to the next entry (or clears, once empty).
   */
  webhookSecrets: DraftWebhookSecretReveal[];
  dismissWebhookSecret: () => void;
}

/**
 * The shape `ConflictError.detail` carries for the confirm-required gate
 * (`backend/services/automation_blueprints_admin.py::save_blueprint_
 * graph`, `backend/constants.py`'s `CONFIRM_REQUIRED_CODE`/`CONFIRM_FLAG_
 * TRIGGER_WEBHOOK_ADDITION`/`_REMOVAL`) — a stable, backend-test-pinned
 * marker, never the human-readable
 * `message` text alone. `ApiError.detail` is typed `string` (matching
 * every OTHER 409/404 body in this codebase), but — exactly like
 * `ModelDeleteBlockers`/`RemoveModelModal`'s established precedent — the
 * transport layer (`packages/api-client/src/http.ts`) passes whatever
 * JSON value the backend actually sent straight through at runtime; this
 * function does the same defensive shape-check that precedent uses
 * rather than trusting the declared type.
 */
interface ConfirmRequiredDetail {
  code: string;
  flag: string;
  affected_instances?: number;
  message: string;
}

function asConfirmRequiredDetail(detail: unknown): ConfirmRequiredDetail | null {
  if (!detail || typeof detail !== "object") return null;
  const d = detail as Record<string, unknown>;
  if (d.code !== "confirm_required" || typeof d.flag !== "string") return null;
  return { code: d.code, flag: d.flag, message: typeof d.message === "string" ? d.message : "" };
}

function graphOf(automation: AutomationOut): DraftGraph {
  return {
    steps: automation.steps ?? [],
    edges: automation.edges ?? [],
    paths: automation.paths ?? [],
  };
}

export function useAutomationDraft({
  client,
  automationId,
  automation,
  onServerAutomationChanged,
}: UseAutomationDraftArgs): UseAutomationDraftResult {
  const [draft, setDraft] = useState<DraftGraph | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [validating, setValidating] = useState(false);
  const [saveError, setSaveError] = useState<DraftSaveError | null>(null);
  const [webhookSecrets, setWebhookSecrets] = useState<DraftWebhookSecretReveal[]>([]);
  // Pending outbound delivery-webhook target URLs for NEW draft steps — keyed by step id, threaded
  // into the save
  // payload's `GraphStepIn.delivery_webhook.target_url`. Never merged into
  // `params` (see `setStepDeliveryWebhookTargetUrl`'s docstring on the
  // result interface).
  const [deliveryWebhookTargetUrls, setDeliveryWebhookTargetUrls] = useState<
    Record<string, string>
  >({});
  const [containerChangeNotice, setContainerChangeNotice] = useState<{
    stepId: string;
    droppedEdges: AutomationEdgeOut[];
  } | null>(null);
  const initializedForRef = useRef<string | null>(null);
  // A synchronous read of the latest draft — `setStepContainer`
  // needs to compute BOTH the new draft AND a side-channel notice of what got
  // dropped in one step, which the `setDraft(prev => ...)` updater form can't
  // do (updaters must stay pure/side-effect-free — see the Escape handler's
  // own comment on this rule). Kept in sync by the effect below; every other
  // mutation still uses the pure updater form.
  const draftRef = useRef<DraftGraph | null>(null);
  useEffect(() => {
    draftRef.current = draft;
  }, [draft]);

  useEffect(() => {
    if (!automationId || !automation) {
      setDraft(null);
      setDirty(false);
      setSaveError(null);
      setWebhookSecrets([]);
      setDeliveryWebhookTargetUrls({});
      setContainerChangeNotice(null);
      initializedForRef.current = null;
      return;
    }
    if (initializedForRef.current === automationId) return;
    initializedForRef.current = automationId;
    setDraft(graphOf(automation));
    setDirty(false);
    setSaveError(null);
    setContainerChangeNotice(null);
    setDeliveryWebhookTargetUrls({});
    // The one-time reveal is scoped to whichever automation minted it: without this, backing out of A's reveal
    // screen via Back/Escape (both skip the "Done" acknowledgement — dirty
    // is already false post-save, so `handleBackFromComposer` never even
    // shows the discard confirm) then opening B left `webhookSecret` set,
    // and `AutomationsScreen` renders the reveal screen off `draftState.
    // webhookSecret` alone — so B's composer would open showing A's
    // already-shown secret instead of the Board.
    setWebhookSecrets([]);
  }, [automationId, automation]);

  const insertStep = useCallback(
    (block: AutomationBlockOut, selectedStepId: string | null, personalSkillId?: string | null) => {
      const column = deriveBoardColumn(block.kind);
      if (!column) return; // unrecognised block kind — nothing to insert as (defensive)

      setDraft((prev) => {
        if (!prev) return prev;
        const newStepId = newId();
        const newStep: AutomationStepOut = {
          id: newStepId,
          block_id: block.id,
          role: block.kind,
          position: computeNextPosition(prev.steps, column),
          params: {},
          output_key: null,
          container_step_id: null,
          next_run_at: null,
          blocked_write_tools: [],
          schedule_summary: null,
          ...(personalSkillId ? { personal_skill_id: personalSkillId } : {}),
        };

        const anchor = computeInsertionEdge({
          role: block.kind,
          column,
          steps: prev.steps,
          selectedStepId,
        });
        const newEdges: AutomationEdgeOut[] = anchor
          ? [
              ...prev.edges,
              {
                id: newId(),
                from_step_id: anchor.from_step_id,
                to_step_id: newStepId,
                outcome_key: null,
              },
            ]
          : prev.edges;

        const newPaths =
          block.kind === "condition"
            ? [...prev.paths, ...seedConditionPaths(newStepId)]
            : prev.paths;

        return { steps: [...prev.steps, newStep], edges: newEdges, paths: newPaths };
      });
      setDirty(true);
      // A stale 422/409/other error from a PREVIOUS save attempt no longer
      // describes the draft the user is now looking at once they've edited it
      // again — e.g. the validation panel
      // would keep listing an issue the user just tried to fix, with no way
      // to tell whether it still applies until they save again.
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    []
  );

  // Field edits — same "no-op once a save has captured its
  // request body" freeze `insertStep`'s callers apply via the UI
  // (`AutomationBoard`/`AutomationBlockPicker`'s `frozen` prop); guarded
  // here too, defensively, the same "second half of the freeze, not the
  // primary one" relationship `AutomationsScreen.handlePickBlock` documents
  // for insertion. Each also clears a stale `saveError` exactly like
  // `insertStep` — a previous 422 no longer describes a
  // draft the user has since edited again.
  // An empty-string field value DELETES the key from `params` rather than
  // persisting `""`: the PUT payload
  // must omit a cleared key entirely, never ship it as `""` — the engine's
  // own coercions (`int(raw_interval)` for a scheduled trigger's
  // `interval_seconds`, the for_each `item_cap` parse) treat an empty string
  // very differently from an absent key (e.g. `int("")` blows up, and a
  // seeded scheduled automation's `interval_seconds: ""` alongside an
  // untouched `cron` silently reinterprets the whole trigger). Applied
  // here, in the one merge every field-edit path (the generic schema
  // renderer AND the condition/for_each special cases) already funnels
  // through, rather than forking the rule per caller.
  const updateStepParams = useCallback(
    (stepId: string, params: Record<string, unknown>) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          steps: prev.steps.map((s) => {
            if (s.id !== stepId) return s;
            const merged: Record<string, unknown> = { ...(s.params ?? {}), ...params };
            for (const [key, value] of Object.entries(params)) {
              if (value === "") delete merged[key];
            }
            // The server's summary describes the SAVED schedule; once a schedule key
            // is edited the card falls back to the raw text until the next save.
            const scheduleEdited =
              "cron" in params ||
              "timezone" in params ||
              "interval_seconds" in params ||
              "jitter_seconds" in params;
            return { ...s, params: merged, ...(scheduleEdited ? { schedule_summary: null } : {}) };
          }),
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /**
   * A NEW draft step's outbound delivery-webhook target URL — a side map, deliberately NOT merged
   * into
   * `params` (mirrors `updateStepParams`'s own "routes to the field the
   * backend actually reads" discipline, just for a field the backend reads
   * from `GraphStepIn.delivery_webhook` instead).
   */
  const setStepDeliveryWebhookTargetUrl = useCallback(
    (stepId: string, targetUrl: string) => {
      if (saving) return;
      setDeliveryWebhookTargetUrls((prev) => ({ ...prev, [stepId]: targetUrl }));
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  const updateStepOutputKey = useCallback(
    (stepId: string, outputKey: string | null) => {
      if (saving) return;
      // A reserved/invalid output_key must never ship — defense in depth alongside the panel's own
      // rejection of the write (`AutomationStepConfigPanel` never calls this
      // for a value that fails `outputKeyError`, but this guard makes the
      // hook itself safe for any future caller too).
      if (outputKey !== null && outputKeyError(outputKey)) return;
      setDraft((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          steps: prev.steps.map((s) => (s.id === stepId ? { ...s, output_key: outputKey } : s)),
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  const updatePath = useCallback(
    (pathId: string, updates: { name?: string; color?: string }) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          paths: prev.paths.map((p) => (p.id === pathId ? { ...p, ...updates } : p)),
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  // ---------------------------------------------------------------------
  // wiring + structural ops (SPEC). Each mutation
  // below carries the same "no-op while a save is in flight" freeze and
  // the same "clears a stale saveError" hygiene as the field-edit
  // mutations above.
  // ---------------------------------------------------------------------

  /**
   * The branch editor — moving a chip between yes/no/always rows.
   * Merge-on-collision: moving a chip
   * onto a row where an equivalent edge (same from/to/outcome) already
   * exists must MERGE, not manufacture a `duplicate_edge` — e.g.
   * `C→X[yes]` + `C→X[no]`, moving the "no" chip to "yes" drops the moved
   * edge so `C→X[yes]` survives alone; a labelled edge moved to "always"
   * where a plain `C→X` edge already exists drops the moved edge the same
   * way. Mirrors `addEdge`'s own duplicate guard.
   */
  const setEdgeOutcome = useCallback(
    (edge: AutomationEdgeOut, outcomeKey: string | null) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        const collides = prev.edges.some(
          (e) =>
            e.id !== edge.id &&
            e.from_step_id === edge.from_step_id &&
            e.to_step_id === edge.to_step_id &&
            (e.outcome_key ?? null) === (outcomeKey ?? null)
        );
        if (collides) {
          // Merge onto the existing row — drop the moved edge rather than
          // create a duplicate_edge.
          return { ...prev, edges: prev.edges.filter((e) => e.id !== edge.id) };
        }
        return {
          ...prev,
          edges: prev.edges.map((e) => (e.id === edge.id ? { ...e, outcome_key: outcomeKey } : e)),
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /** The fan-in editor — checking an eligible upstream step adds a plain edge. */
  const addEdge = useCallback(
    (fromId: string, toId: string) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        const exists = prev.edges.some(
          (e) =>
            e.from_step_id === fromId && e.to_step_id === toId && (e.outcome_key ?? null) === null
        );
        if (exists) return prev; // never produce a duplicate_edge
        return {
          ...prev,
          edges: [
            ...prev.edges,
            { id: newId(), from_step_id: fromId, to_step_id: toId, outcome_key: null },
          ],
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /** The fan-in editor/the false-branch toggle — unchecking/removing a specific edge. */
  const removeEdge = useCallback(
    (edge: AutomationEdgeOut) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        return { ...prev, edges: prev.edges.filter((e) => e.id !== edge.id) };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /** Splice-on-delete — see `spliceStepDeletion` for the matrix. */
  const deleteStep = useCallback(
    (stepId: string) => {
      if (saving) return;
      setDraft((prev) => (prev ? spliceStepDeletion(prev, stepId) : prev));
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /**
   * Container assignment (the container exclusion). Reads/writes via
   * `draftRef` rather than the pure updater form (see that ref's own
   * comment) because this mutation ALSO needs to report what it dropped —
   * a side output the pure `setDraft(prev => ...)` form can't produce.
   */
  const setStepContainer = useCallback(
    (stepId: string, containerId: string | null) => {
      if (saving) return;
      const prev = draftRef.current;
      if (!prev) return;
      const steps = prev.steps.map((s) =>
        s.id === stepId ? { ...s, container_step_id: containerId } : s
      );
      const dropped: AutomationEdgeOut[] = [];
      const edges = prev.edges.filter((e) => {
        if (e.from_step_id !== stepId && e.to_step_id !== stepId) return true;
        const eligibility = computeFanInEligibility(steps, prev.edges, e.to_step_id);
        if (eligibility.get(e.from_step_id) === false) {
          dropped.push(e);
          return false;
        }
        return true;
      });
      setDraft({ ...prev, steps, edges });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(dropped.length > 0 ? { stepId, droppedEdges: dropped } : null);
    },
    [saving]
  );

  /** The false-branch toggle — "remove the no branch". */
  const removePath = useCallback(
    (pathId: string) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        const target = prev.paths.find((p) => p.id === pathId);
        if (!target) return prev;
        return {
          ...prev,
          paths: prev.paths.filter((p) => p.id !== pathId),
          edges: prev.edges.filter(
            (e) =>
              !(e.from_step_id === target.condition_step_id && e.outcome_key === target.outcome_key)
          ),
        };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  /** The false-branch toggle — "add an outcome" restores the false branch. */
  const addFalsePath = useCallback(
    (conditionStepId: string) => {
      if (saving) return;
      setDraft((prev) => {
        if (!prev) return prev;
        const already = prev.paths.some(
          (p) => p.condition_step_id === conditionStepId && p.when === "false"
        );
        if (already) return prev;
        return { ...prev, paths: [...prev.paths, buildFalsePath(conditionStepId, prev.paths)] };
      });
      setDirty(true);
      setSaveError(null);
      setContainerChangeNotice(null);
    },
    [saving]
  );

  const clearContainerChangeNotice = useCallback(() => setContainerChangeNotice(null), []);

  // Shared by `save` AND `validate` — the SAME payload for
  // the SAME draft, so a Validate call describes exactly what a Save would
  // attempt (never a drifted/approximate copy). `version` is still threaded
  // through (same request schema either endpoint accepts) even though
  // `validate_automation_graph` ignores it server-side — see that
  // endpoint's docstring for why.
  const buildGraphSavePayload = useCallback((): AutomationGraphSave | null => {
    if (!automation || !draft) return null;
    return {
      steps: draft.steps.map((s): GraphStepIn => {
        const targetUrl = deliveryWebhookTargetUrls[s.id]?.trim();
        return {
          id: s.id,
          block_id: s.block_id,
          role: s.role,
          position: s.position,
          params: s.params ?? {},
          output_key: s.output_key ?? null,
          container_step_id: s.container_step_id ?? null,
          // A personal-skill step names its skill on the step
          // (block_id is the generic block). Echoed for an existing step
          // too; a broken step (skill deleted) has none to send — omitting
          // it means "unchanged" on the server.
          ...(s.personal_skill_id ? { personal_skill_id: s.personal_skill_id } : {}),
          // Only sent for a step that actually has a pending target URL
          // (i.e. a NEW delivery/webhook step the user filled in) — an
          // existing step, or one with nothing typed, omits the field
          // entirely so the backend's identity-preservation branch (an
          // `existing` step is never inspected for `delivery_webhook`)
          // and "missing target_url" validation both see exactly what
          // they expect.
          ...(targetUrl ? { delivery_webhook: { target_url: targetUrl } } : {}),
        };
      }),
      edges: draft.edges.map(
        (e): GraphEdgeIn => ({
          from_step_id: e.from_step_id,
          to_step_id: e.to_step_id,
          outcome_key: e.outcome_key ?? null,
        })
      ),
      paths: draft.paths.map(
        (p): GraphPathIn => ({
          id: p.id,
          condition_step_id: p.condition_step_id,
          outcome_key: p.outcome_key,
          name: p.name,
          color: p.color,
          when: p.when,
        })
      ),
      version: automation.updated_at,
    };
  }, [automation, draft, deliveryWebhookTargetUrls]);

  const save = useCallback(
    async (extra?: Record<string, boolean>) => {
      if (!automationId || !draft) return;
      const body = buildGraphSavePayload();
      if (!body) return;
      setSaving(true);
      setSaveError(null);
      try {
        const updated = await client.saveAutomationGraph(automationId, body, extra);
        setDraft(graphOf(updated));
        setDirty(false);
        setContainerChangeNotice(null);
        setDeliveryWebhookTargetUrls({});
        // Inbound first, then outbound — mirrors AutomationsScreen's own
        // compose-time revealQueue ordering. A save can mint BOTH sidecars at
        // once (a new webhook-trigger step and a new delivery/webhook step in
        // the same PUT), so this is a queue, not an either/or. A save can also mint MORE THAN ONE new
        // trigger/webhook step's credential at once (no single-trigger
        // constraint) — read every entry `webhooks[]` carries a secret for
        // (rather than the retired compat singular, which only ever
        // mirrored the FIRST entry and would have silently dropped every
        // reveal after the first).
        const reveals: DraftWebhookSecretReveal[] = [];
        for (const webhook of updated.webhooks ?? []) {
          if (!webhook.secret) continue;
          reveals.push({
            direction: "inbound",
            url: webhook.url,
            secret: webhook.secret,
            authType: webhook.auth_mode ?? null,
            signatureHeader: webhook.signature_header ?? null,
          });
        }
        if (updated.delivery_webhook_secret) {
          // The outbound reveal's "url" is the user-supplied delivery target,
          // known client-side only (AutomationOut carries no
          // target_url field; mirrors handleCreate's own body.delivery_target_url
          // read in AutomationsScreen for the compose-time equivalent). Falls
          // back to whichever delivery step just got a pending URL typed in.
          const mintedStepId = draft.steps.find(
            (s) => s.role === "delivery" && deliveryWebhookTargetUrls[s.id]?.trim()
          )?.id;
          const url = mintedStepId ? deliveryWebhookTargetUrls[mintedStepId] : undefined;
          if (url) {
            reveals.push({
              direction: "outbound",
              url,
              secret: updated.delivery_webhook_secret,
              authType: updated.delivery_webhook_auth_type ?? null,
              signatureHeader: updated.delivery_webhook_signature_header ?? null,
            });
          }
        }
        if (reveals.length > 0) setWebhookSecrets(reveals);
        onServerAutomationChanged?.(updated);
      } catch (e) {
        if (e instanceof AutomationGraphValidationError) {
          setSaveError({ kind: "validation", issues: e.issues });
        } else if (e instanceof ApiError && e.status === 409) {
          // Two structurally-identical 409s share this status: an optimistic-
          // concurrency version mismatch ("conflict", the pre-existing case)
          // and the admin-only webhook-add/remove confirm gate — distinguished
          // by the backend's structured `ConflictError.detail`
          // (`asConfirmRequiredDetail`), never by parsing `message`. Never matches an employee save: the user composer's
          // own client ignores `extra` and the backend never raises this
          // detail shape for a private automation.
          const detail = asConfirmRequiredDetail((e as unknown as { detail?: unknown }).detail);
          setSaveError(
            detail
              ? { kind: "confirm_required", message: detail.message, flag: detail.flag }
              : { kind: "conflict" }
          );
        } else {
          setSaveError({
            kind: "other",
            message: e instanceof Error ? e.message : "Failed to save this automation.",
          });
        }
      } finally {
        setSaving(false);
      }
    },
    [
      client,
      automationId,
      draft,
      buildGraphSavePayload,
      deliveryWebhookTargetUrls,
      onServerAutomationChanged,
    ]
  );

  /**
   * The composer's Validate button — runs the current draft
   * through the read-only validate endpoint. Never touches `dirty`/`draft`
   * (nothing is written, nothing changes shape) and carries no `saving`
   * freeze of its own mutation callbacks — it's a read, not a write.
   */
  const validate = useCallback(async (): Promise<boolean> => {
    if (!automationId) return false;
    const body = buildGraphSavePayload();
    if (!body) return false;
    // Staleness guard — see the result interface's
    // `validate` docstring. Captured BEFORE the request so it reflects
    // exactly the draft `body` was built from; compared against
    // `draftRef.current` (kept live by the effect above) once the response
    // lands. Any mutation replaces the draft object wholesale (every
    // setter in this file does `setDraft({...prev, ...})` /
    // `setDraft(graphOf(...))`), so reference inequality alone is a
    // reliable "did this response arrive too late" check.
    const draftAtRequest = draft;
    setValidating(true);
    try {
      const result = await client.validateAutomationGraph(automationId, body);
      if (draftRef.current !== draftAtRequest) return false; // stale — drop silently
      const issues = result.issues ?? [];
      if (issues.length > 0) {
        setSaveError({ kind: "validation", issues });
        return false;
      }
      // Clears any stale issue list from a PRIOR validate/save attempt —
      // this exact draft is now known-clean.
      setSaveError(null);
      return true;
    } catch (e) {
      if (draftRef.current !== draftAtRequest) return false; // stale — drop silently
      setSaveError({
        kind: "other",
        message: e instanceof Error ? e.message : "Failed to validate this automation.",
      });
      return false;
    } finally {
      setValidating(false);
    }
  }, [client, automationId, buildGraphSavePayload, draft]);

  // Standing step issues of an OWN automation (the only kind
  // with a persona). The validate endpoint reports a stored step the
  // persona stopped offering (`skill_not_offered_by_persona`) without
  // blocking a save, so the composer asks once per loaded server version
  // and marks the card; nothing else about the draft depends on it.
  const [serverStandingIssues, setServerStandingIssues] = useState<GraphValidationIssue[]>([]);
  const standingVersion = automation?.updated_at ?? null;
  const standingPersonaId = automation?.persona_id ?? null;
  // biome-ignore lint/correctness/useExhaustiveDependencies: keyed on the loaded server version only — `automation`/`client` identity churn must not refire the request.
  useEffect(() => {
    setServerStandingIssues([]);
    if (!automationId || !automation || !standingPersonaId) return;
    let cancelled = false;
    const server = graphOf(automation);
    const body: AutomationGraphSave = {
      steps: server.steps.map(
        (s): GraphStepIn => ({
          id: s.id,
          block_id: s.block_id,
          role: s.role,
          position: s.position,
          params: s.params ?? {},
          output_key: s.output_key ?? null,
          container_step_id: s.container_step_id ?? null,
          ...(s.personal_skill_id ? { personal_skill_id: s.personal_skill_id } : {}),
        })
      ),
      edges: server.edges.map(
        (e): GraphEdgeIn => ({
          from_step_id: e.from_step_id,
          to_step_id: e.to_step_id,
          outcome_key: e.outcome_key ?? null,
        })
      ),
      paths: server.paths.map(
        (p): GraphPathIn => ({
          id: p.id,
          condition_step_id: p.condition_step_id,
          outcome_key: p.outcome_key,
          name: p.name,
          color: p.color,
          when: p.when,
        })
      ),
      version: automation.updated_at,
    };
    Promise.resolve()
      .then(() => client.validateAutomationGraph(automationId, body))
      .then((result) => {
        if (cancelled) return;
        setServerStandingIssues(
          (result?.issues ?? []).filter((i) => i.step_id && STANDING_STEP_ISSUE_CODES.has(i.code))
        );
      })
      .catch(() => {
        // A failed look-up only means no marker; Validate/Save still report.
      });
    return () => {
      cancelled = true;
    };
  }, [automationId, standingVersion, standingPersonaId]);

  const standingIssues = useMemo<GraphValidationIssue[]>(() => {
    const steps = draft?.steps ?? [];
    const present = new Set(steps.map((s) => s.id));
    const out: GraphValidationIssue[] = serverStandingIssues.filter(
      (i) => i.step_id && present.has(i.step_id)
    );
    for (const s of steps) {
      if (s.personal_skill_deleted) {
        out.push({
          code: "personal_skill_deleted",
          message: PERSONAL_SKILL_DELETED_MESSAGE,
          step_id: s.id,
        });
      }
    }
    return out;
  }, [draft, serverStandingIssues]);

  const discard = useCallback(() => {
    if (!automation) return;
    setDraft(graphOf(automation));
    setDirty(false);
    setSaveError(null);
    setContainerChangeNotice(null);
    setDeliveryWebhookTargetUrls({});
  }, [automation]);

  const reloadAfterConflict = useCallback(async () => {
    if (!automationId) return;
    try {
      const fresh = await client.getAutomation(automationId);
      setDraft(graphOf(fresh));
      setDirty(false);
      setSaveError(null);
      setContainerChangeNotice(null);
      setDeliveryWebhookTargetUrls({});
      onServerAutomationChanged?.(fresh);
    } catch {
      // The reload itself failed — leave saveError as the 409 conflict so
      // the "reload" action is still offered and can be retried.
    }
  }, [client, automationId, onServerAutomationChanged]);

  /** Advances past the front of the reveal queue — the next entry (if any) renders in its place. */
  const dismissWebhookSecret = useCallback(() => setWebhookSecrets((prev) => prev.slice(1)), []);

  return {
    draft,
    dirty,
    insertStep,
    standingIssues,
    updateStepParams,
    setStepDeliveryWebhookTargetUrl,
    deliveryWebhookTargetUrls,
    updateStepOutputKey,
    updatePath,
    setEdgeOutcome,
    addEdge,
    removeEdge,
    deleteStep,
    setStepContainer,
    removePath,
    addFalsePath,
    containerChangeNotice,
    clearContainerChangeNotice,
    saving,
    saveError,
    save,
    validate,
    validating,
    discard,
    reloadAfterConflict,
    webhookSecrets,
    dismissWebhookSecret,
  };
}
