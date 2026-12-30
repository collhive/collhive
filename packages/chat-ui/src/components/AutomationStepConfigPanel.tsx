import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
  GraphValidationIssue,
} from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import {
  BOARD_COLUMNS,
  computeAvailableRoots,
  computeFeedsInto,
  countContainedSteps,
  deriveBoardColumn,
  fieldIsRenderedForStep,
  insertTokenAtCursor,
  isPersonalSkillStep,
  isStepWriteBlocked,
  mapGraphIssueCodeToField,
  outputKeyError,
  slugifyOutputKey,
  stepRoleLabel,
} from "../automationBoardLogic";
import type { SchedulePreviewFn } from "../useSchedulePreview";
import { glyphFor } from "./AutomationBlockPickerRow";
import AutomationConditionConfigFields from "./AutomationConditionConfigFields";
import AutomationContainerSelect from "./AutomationContainerSelect";
import AutomationFanInEditor from "./AutomationFanInEditor";
import AutomationFeedsIntoSection from "./AutomationFeedsIntoSection";
import AutomationForEachConfigFields from "./AutomationForEachConfigFields";
import AutomationReferenceHints from "./AutomationReferenceHints";
import AutomationRunsAsYouFootnote from "./AutomationRunsAsYouFootnote";
import PersonalSkillMarker from "./PersonalSkillMarker";
import ScheduleEditor from "./ScheduleEditor";
import type { SchemaParamFieldRegistration } from "./SchemaParamField";
import SchemaParamFields from "./SchemaParamFields";

interface Props {
  step: AutomationStepOut;
  block: AutomationBlockOut | undefined;
  /** The draft's own steps/edges (`computeAvailableRoots` input; also 's fan-in/container/branch editors). */
  draftSteps: AutomationStepOut[];
  draftEdges: AutomationEdgeOut[];
  /** block_id -> block, merged across every kind (chip/checkbox/select display names). */
  blockById: Map<string, AutomationBlockOut>;
  /** This condition step's own outcome rows, when `step.role === "condition"` — empty otherwise. */
  paths: AutomationPathOut[];
  /** The last failed save's validation issues (unfiltered — this panel does its own `step_id` filtering). */
  issues: GraphValidationIssue[];
  /** Standing problems of THIS stored step (deleted personal skill, skill the persona stopped offering) — listed under the title; unfiltered, this panel picks its own step's. */
  standingIssues?: GraphValidationIssue[];
  /** The skill name of a personal-skill step (the panel title), when known. */
  personalSkillName?: string | null;
  /** Personal skill id -> display name, for the other steps this panel lists (fan-in sources). */
  personalSkillNames?: ReadonlyMap<string, string>;
  onUpdateParams: (stepId: string, params: Record<string, unknown>) => void;
  /** The backend's schedule preview behind a scheduled trigger's editor. */
  previewSchedule?: SchedulePreviewFn;
  /** False while the scheduled trigger's schedule is invalid or its preview has not come back valid - the host blocks Save on it. */
  onScheduleValidityChange?: (ok: boolean, invalid: boolean) => void;
  /**
   * True iff `step`'s id is absent from the server-truth automation this
   * draft was seeded from — gates the Target
   * URL field below: only a NEW `delivery/webhook` step needs one (an
   * EXISTING one keeps its stored sidecar untouched; there is no rotation
   * endpoint yet to edit it through).
   */
  isNewStep?: boolean;
  /** The step's "Tool approvals" entry (it has a tool that writes or asks); null = none. */
  toolApprovals?: { needs: boolean; onOpen: () => void } | null;
  /** The pending target URL for a NEW `delivery/webhook` step — controlled from `useAutomationDraft`'s `deliveryWebhookTargetUrls` map. */
  deliveryWebhookTargetUrl?: string;
  /** Routes to `GraphStepIn.delivery_webhook.target_url` on save, NEVER `params`. */
  onChangeDeliveryWebhookTargetUrl?: (stepId: string, targetUrl: string) => void;
  onUpdateOutputKey: (stepId: string, outputKey: string | null) => void;
  onUpdatePath: (pathId: string, updates: { name?: string; color?: string }) => void;
  /** The branch editor. */
  onSetEdgeOutcome: (edge: AutomationEdgeOut, outcomeKey: string | null) => void;
  /** The fan-in editor. */
  onAddEdge: (fromId: string, toId: string) => void;
  onRemoveEdge: (edge: AutomationEdgeOut) => void;
  /** Splice-on-delete. */
  onDeleteStep: (stepId: string) => void;
  /** Container assignment. */
  onSetStepContainer: (stepId: string, containerId: string | null) => void;
  /** The most recent container-change drop notice from the hook. */
  containerChangeNotice: { droppedEdges: AutomationEdgeOut[] } | null;
  /** Dismisses `containerChangeNotice`. */
  onDismissContainerChangeNotice: () => void;
  /** The false-branch toggle. */
  onRemovePath: (pathId: string) => void;
  onAddFalsePath: (conditionStepId: string) => void;
  onClose: () => void;
  /** True while a save is in flight (same save-in-flight freeze the picker/Board already apply). */
  frozen?: boolean;
}

const SCHEDULE_KEYS = ["cron", "timezone", "interval_seconds", "jitter_seconds"];

/** The block's parameter schema minus the keys the schedule editor owns. */
function withoutScheduleKeys(schema: AutomationBlockOut["parameter_schema"]) {
  const properties = (schema as { properties?: Record<string, Record<string, unknown>> } | null)
    ?.properties;
  if (!properties) return schema as { properties?: Record<string, Record<string, unknown>> };
  return {
    ...(schema as object),
    properties: Object.fromEntries(
      Object.entries(properties).filter(([key]) => !SCHEDULE_KEYS.includes(key))
    ),
  };
}

/** A scheduled trigger step's params as the schedule editor's value. */
function scheduleValueOf(params: AutomationStepOut["params"]) {
  const p = (params ?? {}) as Record<string, unknown>;
  const interval = Number(p.interval_seconds);
  return {
    cron: typeof p.cron === "string" ? p.cron : "",
    timezone: typeof p.timezone === "string" ? p.timezone : "",
    intervalSeconds: Number.isFinite(interval) && interval > 0 ? interval : null,
    jitterSeconds:
      Number.isInteger(Number(p.jitter_seconds)) && Number(p.jitter_seconds) > 0
        ? Number(p.jitter_seconds)
        : null,
  };
}

/** Which field is the sensible default insertion target for a hint chip, before the user has focused anything. */
function defaultFieldKey(
  step: AutomationStepOut,
  block: AutomationBlockOut | undefined
): string | null {
  if (step.role === "condition") return "left_ref";
  if (step.role === "for_each") return "list_ref";
  const properties = (
    block?.parameter_schema as { properties?: Record<string, unknown> } | undefined
  )?.properties;
  const firstKey = properties ? Object.keys(properties)[0] : undefined;
  return firstKey ?? null;
}

/**
 * The docked config panel (SPEC) — selecting a card opens
 * this in the SAME slot `AutomationBlockPicker` uses. Handoff-style
 * header (kind glyph + mono "STAGE · KIND" label) + a Done footer that just
 * closes — edits are live-in-draft, Save (the toolbar button) commits.
 * View-agnostic by construction (pinned): takes only the
 * selected step/paths/draft-slice it needs, never a `Board`/`Canvas`
 * internal — so it docks over BOTH views unchanged (the Canvas uses the exact same panel instance/props shape the Board already
 * used). Also carries the two read-only sections the superseded bespoke
 * Canvas inspector uniquely had — FEEDS INTO
 * (`AutomationFeedsIntoSection`) and the "Runs as you · read-only"
 * footnote (`AutomationRunsAsYouFootnote`) — folded in here rather
 * than duplicated into a second component, so they render identically
 * regardless of which view is active.
 */
export default function AutomationStepConfigPanel({
  step,
  block,
  draftSteps,
  draftEdges,
  blockById,
  paths,
  issues,
  standingIssues = [],
  personalSkillName,
  personalSkillNames,
  onUpdateParams,
  previewSchedule,
  onScheduleValidityChange,
  isNewStep = false,
  toolApprovals = null,
  deliveryWebhookTargetUrl = "",
  onChangeDeliveryWebhookTargetUrl,
  onUpdateOutputKey,
  onUpdatePath,
  onSetEdgeOutcome,
  onAddEdge,
  onRemoveEdge,
  onDeleteStep,
  onSetStepContainer,
  containerChangeNotice,
  onDismissContainerChangeNotice,
  onRemovePath,
  onAddFalsePath,
  onClose,
  frozen = false,
}: Props) {
  const fieldElsRef = useRef<Record<string, HTMLInputElement | HTMLTextAreaElement | null>>({});
  const [activeFieldKey, setActiveFieldKey] = useState<string | null>(defaultFieldKey(step, block));
  // The delete-step confirm — same local inline-confirm
  // convention as `AutomationConditionConfigFields`' false-branch remove
  // and `AutomationsScreen`'s discard/reload confirms ("confirm at the UI,
  // never silently" — the same precedent).
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  // The caret to restore after a hint-chip insert — `insertTokenAtCursor`'s returned cursor, applied in
  // the effect below on the NEXT render, once the field's `value` prop has
  // actually caught up with the inserted text. Without this, a controlled
  // input's caret resets to the end of the whole string on every insert
  // after the first (the only reason the first one looked right is that an
  // empty field's "end" and "right after the token" are the same position).
  const pendingCursorRef = useRef<{ key: string; cursor: number } | null>(null);
  // Local echo of the output_key field — decoupled from `step.output_key` so a RESERVED candidate (e.g.
  // "trigger") is visible (with its inline message) the instant it's typed,
  // while `onUpdateOutputKey` is never called for it — the draft's real
  // output_key stays at its prior valid value/absent, so it can never ship
  // in the PUT payload. Seeded from the step's current value; a step switch
  // gets a fresh instance of this whole component (`AutomationsScreen` keys
  // the panel by `selectedStepId`), so this never needs
  // to resync mid-life.
  const [localOutputKey, setLocalOutputKey] = useState(step.output_key ?? "");

  useEffect(() => {
    const pending = pendingCursorRef.current;
    if (!pending) return;
    pendingCursorRef.current = null;
    const el = fieldElsRef.current[pending.key];
    if (!el) return;
    el.focus();
    el.setSelectionRange(pending.cursor, pending.cursor);
  });

  function registerField(key: string): SchemaParamFieldRegistration {
    return {
      ref: (el) => {
        fieldElsRef.current[key] = el;
      },
      onFocus: () => setActiveFieldKey(key),
    };
  }

  function handleInsertToken(token: string) {
    const key = activeFieldKey;
    if (!key) return;
    const params = (step.params ?? {}) as Record<string, unknown>;
    const currentValue = typeof params[key] === "string" ? (params[key] as string) : "";
    const el = fieldElsRef.current[key];
    const { value, cursor } = insertTokenAtCursor(
      currentValue,
      el?.selectionStart ?? null,
      el?.selectionEnd ?? null,
      token
    );
    pendingCursorRef.current = { key, cursor };
    onUpdateParams(step.id, { [key]: value });
  }

  function handleOutputKeyChange(raw: string) {
    const slug = slugifyOutputKey(raw);
    setLocalOutputKey(slug);
    if (outputKeyError(slug)) return; // reserved — no-op the draft write, never ships
    onUpdateOutputKey(step.id, slug === "" ? null : slug);
  }

  const stepIssues = issues.filter((i) => i.step_id === step.id);
  const fieldErrors: Record<string, string> = {};
  for (const issue of stepIssues) {
    const field = mapGraphIssueCodeToField(issue.code);
    if (field && !fieldErrors[field]) fieldErrors[field] = issue.message;
  }

  const stage = BOARD_COLUMNS.find((c) => c.id === deriveBoardColumn(step.role))?.label ?? "";
  const title = personalSkillName ?? block?.display_name ?? `${step.role} step`;
  const stepStandingIssues = standingIssues.filter((i) => i.step_id === step.id);
  const roots = computeAvailableRoots({
    steps: draftSteps,
    edges: draftEdges,
    targetStepId: step.id,
  });
  // Triggers get the output_key field too — the runner resolves a root trigger's key and
  // `computeAvailableRoots` already offers a trigger's key as a chip, so it
  // is a legitimate bearer. Delivery stays hidden (terminal — nothing
  // downstream could ever reference it). `fieldIsRenderedForStep` is the
  // single source of truth this and the panel-list declutter guard
  // (`AutomationsScreen`'s `topPanelIssues`) both key off.
  const showOutputKey = fieldIsRenderedForStep("output_key", step.role, block);
  const outputKeyLiveError = outputKeyError(localOutputKey);
  const outputKeyDisplayError = outputKeyLiveError ?? fieldErrors.output_key;

  return (
    <div
      data-automation-step-config-panel="true"
      style={{
        width: 392,
        maxWidth: "100%",
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        border: "1px solid var(--color-composer-hairline)",
        borderRadius: 0,
        background: "var(--color-composer-surface)",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          height: 44,
          flexShrink: 0,
          padding: "0 14px",
          background: "var(--color-composer-chrome)",
          borderBottom: "1px solid var(--color-composer-hairline)",
          display: "flex",
          alignItems: "center",
          gap: 9,
        }}
      >
        {glyphFor(step.role, isStepWriteBlocked(step) && !isPersonalSkillStep(step))}
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 9,
            fontWeight: 500,
            letterSpacing: "0.15em",
            // Text-dim, not text-faint (the mapping for this eyebrow slot).
            color: "var(--color-composer-text-dim)",
            flex: 1,
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {stage} · {stepRoleLabel(step.role)}
        </span>
      </div>

      <div
        style={{
          flex: 1,
          overflowY: "auto",
          padding: 14,
          display: "flex",
          flexDirection: "column",
          gap: 15,
        }}
      >
        <span style={{ fontSize: 12.5, fontWeight: 500, color: "var(--color-composer-text)" }}>
          {title}
          {step.personal_skill_id && (
            <>
              {" "}
              <PersonalSkillMarker />
            </>
          )}
        </span>

        {stepStandingIssues.length > 0 && (
          <div
            role="alert"
            data-testid="automation-step-standing-issues"
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              lineHeight: 1.5,
              color: "var(--color-composer-danger-text)",
            }}
          >
            {stepStandingIssues.map((i) => (
              <div key={`${i.code}:${i.message}`}>{i.message}</div>
            ))}
          </div>
        )}

        {step.role === "condition" ? (
          <AutomationConditionConfigFields
            step={step}
            block={block}
            paths={paths}
            draftSteps={draftSteps}
            draftEdges={draftEdges}
            blockById={blockById}
            personalSkillNames={personalSkillNames}
            fieldErrors={fieldErrors}
            disabled={frozen}
            onChangeParams={(params) => onUpdateParams(step.id, params)}
            onChangePath={onUpdatePath}
            onSetEdgeOutcome={onSetEdgeOutcome}
            onRemovePath={onRemovePath}
            onAddFalsePath={onAddFalsePath}
            registerField={registerField}
          />
        ) : step.role === "for_each" ? (
          <AutomationForEachConfigFields
            step={step}
            block={block}
            fieldErrors={fieldErrors}
            disabled={frozen}
            onChangeParams={(params) => onUpdateParams(step.id, params)}
            registerField={registerField}
          />
        ) : (
          <>
            {step.role === "trigger" && block?.subtype === "scheduled" && (
              <ScheduleEditor
                tone="composer"
                allowInterval
                disabled={frozen}
                value={scheduleValueOf(step.params)}
                previewSchedule={previewSchedule}
                onValidityChange={onScheduleValidityChange}
                externalError={
                  fieldErrors?.cron ??
                  fieldErrors?.timezone ??
                  fieldErrors?.interval_seconds ??
                  fieldErrors?.jitter_seconds
                }
                onChange={(v) =>
                  onUpdateParams(step.id, {
                    cron: v.cron,
                    timezone: v.cron ? v.timezone : "",
                    interval_seconds: v.intervalSeconds ?? "",
                    jitter_seconds: v.jitterSeconds ?? "",
                  })
                }
              />
            )}
            {!(step.role === "trigger" && block?.subtype === "scheduled") ||
            Object.keys(withoutScheduleKeys(block?.parameter_schema)?.properties ?? {}).length >
              0 ? (
              <SchemaParamFields
                schema={
                  step.role === "trigger" && block?.subtype === "scheduled"
                    ? withoutScheduleKeys(block?.parameter_schema)
                    : block?.parameter_schema
                }
                values={Object.fromEntries(
                  Object.entries((step.params ?? {}) as Record<string, unknown>).map(([k, v]) => [
                    k,
                    typeof v === "string" ? v : String(v ?? ""),
                  ])
                )}
                onChange={(key, value) => onUpdateParams(step.id, { [key]: value })}
                disabled={frozen}
                fieldErrors={fieldErrors}
                registerField={registerField}
              />
            ) : null}
            {step.role === "trigger" && block?.subtype === "scheduled" && (
              <span
                style={{
                  fontFamily: "var(--font-composer-mono)",
                  fontSize: 10.5,
                  lineHeight: 1.5,
                  color: "var(--color-composer-text-dim-2)",
                }}
              >
                The next run recomputes when you Save.
              </span>
            )}
            {/* Target URL — only for a NEW
                delivery/webhook step; an EXISTING one keeps its stored
                sidecar (no rotation endpoint yet, so nothing here would be
                editable anyway). Routes to delivery_webhook.target_url on
                save, never params — see onChangeDeliveryWebhookTargetUrl's
                docstring on the Props interface. */}
            {step.role === "delivery" && block?.subtype === "webhook" && isNewStep && (
              <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                <label
                  htmlFor="step-delivery-webhook-target-url"
                  style={{
                    fontSize: 9,
                    fontFamily: "var(--font-composer-mono)",
                    fontWeight: 500,
                    letterSpacing: "0.14em",
                    color: "var(--color-composer-text-faint)",
                    textTransform: "uppercase",
                  }}
                >
                  Target URL
                </label>
                <input
                  id="step-delivery-webhook-target-url"
                  type="text"
                  value={deliveryWebhookTargetUrl}
                  disabled={frozen}
                  onChange={(e) => onChangeDeliveryWebhookTargetUrl?.(step.id, e.target.value)}
                  placeholder="https://example.com/webhook"
                  style={{
                    width: "100%",
                    background: "var(--color-composer-field)",
                    border: "1px solid var(--color-composer-border)",
                    borderRadius: 0,
                    padding: "9px 11px",
                    fontSize: 12.5,
                    color: "var(--color-composer-text)",
                    outline: "none",
                    fontFamily: "var(--font-composer-sans)",
                    boxSizing: "border-box",
                  }}
                />
                <span
                  style={{
                    fontFamily: "var(--font-composer-mono)",
                    fontSize: 10.5,
                    color: "var(--color-composer-text-ghost)",
                  }}
                >
                  CollHive will POST each result here, HTTPS only. A signing secret is generated and
                  shown once you Save.
                </span>
              </div>
            )}
          </>
        )}

        <AutomationReferenceHints roots={roots} onInsert={handleInsertToken} />

        {showOutputKey && (
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <label
              htmlFor="step-output-key"
              style={{
                fontSize: 9,
                fontFamily: "var(--font-composer-mono)",
                fontWeight: 500,
                letterSpacing: "0.14em",
                color: "var(--color-composer-text-faint)",
                textTransform: "uppercase",
              }}
            >
              Output key (optional)
            </label>
            <input
              id="step-output-key"
              type="text"
              value={localOutputKey}
              disabled={frozen}
              onChange={(e) => handleOutputKeyChange(e.target.value)}
              placeholder="e.g. overdue_invoices"
              style={{
                width: "100%",
                background: "var(--color-composer-field)",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                padding: "9px 11px",
                fontSize: 12.5,
                color: "var(--color-composer-text)",
                outline: "none",
                fontFamily: "var(--font-composer-mono)",
                boxSizing: "border-box",
              }}
            />
            {outputKeyDisplayError ? (
              <span
                style={{
                  fontSize: 11,
                  fontFamily: "var(--font-composer-mono)",
                  color: "var(--color-composer-danger-text)",
                }}
              >
                {outputKeyDisplayError}
              </span>
            ) : (
              <span
                style={{
                  fontFamily: "var(--font-composer-mono)",
                  fontSize: 10.5,
                  color: "var(--color-composer-text-ghost)",
                }}
              >
                Lets a later step reference this one's result as {"{"}
                {localOutputKey || "…"}
                {"}"}.
              </span>
            )}
          </div>
        )}

        {/* The fan-in editor — any selected non-trigger
            step gets a "receives from" checkbox list. */}
        {step.role !== "trigger" && (
          <AutomationFanInEditor
            targetStepId={step.id}
            steps={draftSteps}
            edges={draftEdges}
            blockById={blockById}
            personalSkillNames={personalSkillNames}
            disabled={frozen}
            onAddEdge={onAddEdge}
            onRemoveEdge={onRemoveEdge}
          />
        )}

        {/* FEEDS INTO — the fan-in editor's read-only
            downstream mirror; every role can have outgoing edges (even a
            delivery, via a fan-out `for_each` sink), so this is unconditional. */}
        <AutomationFeedsIntoSection
          targets={computeFeedsInto(step.id, draftSteps, draftEdges, blockById, personalSkillNames)}
        />

        {/* Container assignment — excludes only a
            trigger (always a root — validator-backed by
            `trigger_step_cannot_be_contained`) and a for_each (the "no
            nesting" rule). A CONDITION is containable (the earlier "their own structural role excludes
            them" exclusion of condition was invented, backed by no
            decision: the validator accepts a condition inside a body, the
            engine runs it, and the Board's locked path-membership rule
            already handles a condition nested in a loop — "loop over items,
            check each one" is a real, engine-supported shape). */}
        {step.role !== "trigger" && step.role !== "for_each" && (
          <AutomationContainerSelect
            step={step}
            loopSteps={draftSteps.filter((s) => s.role === "for_each")}
            blockById={blockById}
            personalSkillNames={personalSkillNames}
            disabled={frozen}
            onSetContainer={onSetStepContainer}
            droppedEdges={containerChangeNotice?.droppedEdges ?? null}
            steps={draftSteps}
            onDismissNotice={onDismissContainerChangeNotice}
          />
        )}

        {toolApprovals && (
          <button
            type="button"
            data-testid="step-tool-approvals"
            onClick={toolApprovals.onOpen}
            style={{
              alignSelf: "flex-start",
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              color: "var(--color-composer-text-dim-2)",
              background: "none",
              border: "none",
              padding: 0,
              cursor: "pointer",
              textDecoration: "underline",
            }}
          >
            {toolApprovals.needs ? "Tool approvals (needs approval)" : "Tool approvals"}
          </button>
        )}

        {/* "Runs as you · read-only" footnote — the
            same fixed copy for every step, near the bottom of the panel
            body per the handoff's own inspector layout. */}
        <AutomationRunsAsYouFootnote />

        {/* Delete step (splice-on-delete). */}
        {confirmingDelete ? (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              padding: "9px 10px",
              border: "1px solid var(--color-composer-danger-border)",
              borderRadius: 0,
              background: "var(--color-composer-danger-wash-09)",
            }}
          >
            <span style={{ flex: 1, fontSize: 11, color: "var(--color-composer-danger-text)" }}>
              {step.role === "for_each"
                ? (() => {
                    // The FULL containment chain (not just direct members — the composer
                    // itself never authors nesting today, so this is
                    // identical to a direct-members count for
                    // composer-built graphs, but stays correct for an
                    // API-authored nested body too.
                    const bodyCount = countContainedSteps(draftSteps, step.id);
                    return `Delete this loop and its ${bodyCount} body step${bodyCount === 1 ? "" : "s"}?`;
                  })()
                : step.role === "condition"
                  ? "Delete this condition? Its branches will be removed."
                  : "Delete this step?"}
            </span>
            <button
              type="button"
              onClick={() => setConfirmingDelete(false)}
              style={{
                padding: "4px 9px",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                background: "none",
                fontSize: 11,
                color: "var(--color-composer-text-secondary)",
                cursor: "pointer",
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => {
                onDeleteStep(step.id);
                setConfirmingDelete(false);
              }}
              style={{
                padding: "4px 9px",
                border: "none",
                borderRadius: 0,
                background: "var(--color-composer-danger)",
                fontSize: 11,
                fontWeight: 600,
                color: "var(--color-composer-danger-ink)",
                cursor: "pointer",
              }}
            >
              Delete
            </button>
          </div>
        ) : (
          <button
            type="button"
            disabled={frozen}
            onClick={() => setConfirmingDelete(true)}
            style={{
              alignSelf: "flex-start",
              padding: "6px 11px",
              border: "1px solid var(--color-composer-danger-border)",
              borderRadius: 0,
              background: "none",
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              color: "var(--color-composer-danger-text)",
              cursor: frozen ? "default" : "pointer",
            }}
          >
            Delete step
          </button>
        )}
      </div>

      <div
        style={{
          flexShrink: 0,
          padding: 14,
          borderTop: "1px solid var(--color-composer-hairline)",
        }}
      >
        <button
          type="button"
          onClick={onClose}
          style={{
            width: "100%",
            // The mock's sheet-footer "Done" metrics (padding 9, radius 7, 11.5px/1.
            padding: "9px",
            border: "none",
            borderRadius: 0,
            background: "var(--color-composer-accent)",
            fontFamily: "var(--font-composer-sans)",
            fontSize: 11.5,
            lineHeight: 1,
            fontWeight: 600,
            color: "var(--color-composer-accent-ink)",
            cursor: "pointer",
          }}
        >
          Done
        </button>
      </div>
    </div>
  );
}
