"use client";

import type { ModelListEntry, PersonaPatch, PersonaResponse } from "@collhive/types";
import { Check, Loader2, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { ModelSetting } from "@/app/admin/_components/ModelSetting";
import { useClient } from "@/lib/client";
import {
  completeEntries,
  entriesEqual,
  type ModelSettingErrorCode,
  modelSettingErrorOf,
} from "@/lib/modelList";
import {
  limitsDraftOf,
  TOOL_CALL_HARD_LIMIT_MAX,
  TOOL_FAILURE_RETRY_LIMIT_MAX,
  type ToolCallLimitErrors,
  toolCallLimitErrorOf,
  validateToolCallLimits,
} from "@/lib/toolCallLimits";

/** The persona fields this form reads — satisfied by `PersonaListItem` (the
 * row the panel is attached to) and `PersonaResponse` alike. */
export interface PersonaModelFields {
  id: string;
  /** The ordered model list: entry 1 is the first choice. */
  models: ModelListEntry[];
  /** The Answer check list: the models that review an answer this persona
   * wrote; empty = the persona offers no answer check. */
  check_models?: ModelListEntry[];
  /** Tool calls per answer (null / absent = no hard
   * limit), the soft limit (null = never ask) and per automation step (null =
   * no limit; absent on an older row: the default). */
  tool_call_hard_limit?: number | null;
  tool_call_soft_limit?: number | null;
  automation_tool_call_hard_limit?: number | null;
  /** Failed tool calls in a row before the answer stops
   * (1–100; absent on an older row: the default 10). */
  tool_failure_retry_limit?: number;
}

/**
 * The persona's "Models" panel — the content of the `InlinePanel` under a
 * persona's row on `/admin/personas` (moved out of the "Edit"
 * panel's `PersonaEditForm`). Two groups, one Save:
 *
 * - the model setting (ONE ordered `models` list, entry 1
 *   the first choice, a chain allowed anywhere), through the shared
 *   `ModelSetting`, and the optional **Answer check** list (`check_models`,
 *   the same control; empty turns the persona's answer check off);
 * - **Tool calls per answer**: the **Hard limit**
 *   (optional, 1–100; empty = no limit) and **Ask to continue after**
 *   (optional, 1–100; empty = never ask; below the hard limit when there is
 *   one), plus **Tool calls per automation step** (optional, 1–100; empty = no
 *   limit; an automation step never uses the chat limits), on the shared
 *   `Input`, validated inline as typed.
 *
 * Save PATCHes only what changed: the limits only when they changed; the
 * model setting whenever it changed, or — as before — when the limits did
 * not (a save with no change re-sends the setting). A 422 renders inline at
 * the field it is about, worded by code (`modelSettingErrorOf` /
 * `toolCallLimitErrorOf`). The dirty guard covers both groups. No outer
 * border/padding of its own — `InlinePanel` supplies both.
 */
export function PersonaModelsForm({
  persona,
  onSaved,
  onCancel,
  onDirtyChange,
}: {
  persona: PersonaModelFields;
  onSaved: (p: PersonaResponse) => void;
  onCancel: () => void;
  /** Reports unsaved changes up to the caller's `InlinePanel dirty={...}`,
   * so Escape mid-edit is a no-op (Cancel/Save stay the explicit way out). */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const client = useClient();
  const [model, setModel] = useState<ModelListEntry[]>(persona.models);
  const [checkModels, setCheckModels] = useState<ModelListEntry[]>(persona.check_models ?? []);
  const [checkError, setCheckError] = useState<ModelSettingErrorCode | null>(null);
  const initialLimits = limitsDraftOf(
    persona.tool_call_hard_limit,
    persona.tool_call_soft_limit,
    persona.automation_tool_call_hard_limit,
    persona.tool_failure_retry_limit
  );
  const [limits, setLimits] = useState(initialLimits);
  const [modelError, setModelError] = useState<ModelSettingErrorCode | null>(null);
  // A refusal from the server, by field — cleared when that field changes.
  const [limitRefusal, setLimitRefusal] = useState<ToolCallLimitErrors>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);

  const modelDirty = !entriesEqual(model, persona.models);
  const checkDirty = !entriesEqual(checkModels, persona.check_models ?? []);
  const limitsDirty =
    limits.hard !== initialLimits.hard ||
    limits.soft !== initialLimits.soft ||
    limits.automation !== initialLimits.automation ||
    limits.failure !== initialLimits.failure;
  const dirty = modelDirty || checkDirty || limitsDirty;
  // Inline validation, as typed — the server's own rules (a refusal wins).
  const limitErrors = { ...validateToolCallLimits(limits), ...limitRefusal };

  // biome-ignore lint/correctness/useExhaustiveDependencies: onDirtyChange's identity is the caller's concern — only the computed `dirty` VALUE should trigger a re-report
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);

  // Same reasoning as PersonaEditForm: a failed
  // save moves focus onto the announced error, not stranded on <body>.
  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  async function submit() {
    if (Object.keys(validateToolCallLimits(limits)).length > 0) return;
    setSaving(true);
    setError(null);
    setModelError(null);
    setCheckError(null);
    setLimitRefusal({});
    try {
      const patch: PersonaPatch = {};
      if (modelDirty || (!limitsDirty && !checkDirty)) {
        patch.models = completeEntries(model);
      }
      if (checkDirty) {
        patch.check_models = completeEntries(checkModels);
      }
      if (limitsDirty) {
        patch.tool_call_hard_limit = limits.hard.trim() === "" ? null : Number(limits.hard);
        patch.tool_call_soft_limit = limits.soft.trim() === "" ? null : Number(limits.soft);
        patch.automation_tool_call_hard_limit =
          limits.automation.trim() === "" ? null : Number(limits.automation);
        patch.tool_failure_retry_limit = Number(limits.failure);
      }
      const updated = await client.admin.patchPersona(persona.id, patch);
      onSaved(updated);
    } catch (e) {
      // A refused model setting (422) — inline at the setting.
      const refusal = modelSettingErrorOf(e);
      if (refusal) {
        if (refusal.setting === "check_models") setCheckError(refusal.code);
        else setModelError(refusal.code);
        return;
      }
      // A refused tool-call limit (422) — inline at its field.
      const limitError = toolCallLimitErrorOf(e);
      if (limitError) {
        setLimitRefusal(limitError);
        return;
      }
      setError(e instanceof Error ? e.message : "Failed to save the model setting");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <ModelSetting
        id="form-persona-model"
        label="Models"
        description="The persona's first choice, then the models tried in order if it fails. A chain stands for its models."
        value={model}
        onChange={(v) => {
          setModel(v);
          setModelError(null);
        }}
        required
        emptyMessage="No models — a persona needs at least one."
        error={modelError}
        disabled={saving}
      />
      <ModelSetting
        id="form-persona-check-model"
        label="Answer check"
        description="The models that review an answer this persona wrote when an employee clicks “Check this answer”. Leave empty to turn the answer check off for this persona."
        value={checkModels}
        onChange={(v) => {
          setCheckModels(v);
          setCheckError(null);
        }}
        emptyMessage="No models — this persona offers no answer check."
        error={checkError}
        disabled={saving}
      />
      <fieldset className="flex flex-col gap-3" aria-describedby="form-persona-tool-limits-help">
        <legend
          className="mb-1 text-[11px] font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Tool calls per answer
        </legend>
        <p
          id="form-persona-tool-limits-help"
          className="text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          In a conversation with several personas, the lowest hard limit and the lowest &ldquo;ask
          to continue&rdquo; among them apply.
        </p>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Input
            id="form-persona-tool-call-hard-limit"
            label="Hard limit"
            type="number"
            inputMode="numeric"
            min={1}
            max={TOOL_CALL_HARD_LIMIT_MAX}
            step={1}
            placeholder="No limit"
            value={limits.hard}
            onChange={(e) => {
              setLimits((prev) => ({ ...prev, hard: e.target.value }));
              setLimitRefusal({});
            }}
            disabled={saving}
            error={limitErrors.hard}
            helper={`The answer stops after this many tool calls (1–${TOOL_CALL_HARD_LIMIT_MAX}) and is written from what was gathered. Leave empty for no limit.`}
          />
          <Input
            id="form-persona-tool-call-soft-limit"
            label="Ask to continue after"
            type="number"
            inputMode="numeric"
            min={1}
            max={TOOL_CALL_HARD_LIMIT_MAX}
            step={1}
            placeholder="Never"
            value={limits.soft}
            onChange={(e) => {
              setLimits((prev) => ({ ...prev, soft: e.target.value }));
              setLimitRefusal({});
            }}
            disabled={saving}
            error={limitErrors.soft}
            helper="After this many tool calls the employee is asked once whether to continue. Leave empty to never ask."
          />
        </div>
        <Input
          id="form-persona-tool-failure-retry-limit"
          label="Failed tool calls in a row before the answer stops"
          type="number"
          inputMode="numeric"
          required
          min={1}
          max={TOOL_FAILURE_RETRY_LIMIT_MAX}
          step={1}
          value={limits.failure}
          onChange={(e) => {
            setLimits((prev) => ({ ...prev, failure: e.target.value }));
            setLimitRefusal({});
          }}
          disabled={saving}
          error={limitErrors.failure}
          helper={`If this many tool calls fail one after another (a success starts the count over), the answer stops with the tool's error (1–${TOOL_FAILURE_RETRY_LIMIT_MAX}, default 10). Applies with or without a hard limit, in chat and in automation steps. In a conversation with several personas the lowest applies.`}
        />
        <Input
          id="form-persona-automation-tool-call-hard-limit"
          label="Tool calls per automation step"
          type="number"
          inputMode="numeric"
          min={1}
          max={TOOL_CALL_HARD_LIMIT_MAX}
          step={1}
          placeholder="No limit"
          value={limits.automation}
          onChange={(e) => {
            setLimits((prev) => ({ ...prev, automation: e.target.value }));
            setLimitRefusal({});
          }}
          disabled={saving}
          error={limitErrors.automation}
          helper={`An automation step run as this persona stops after this many tool calls (1–${TOOL_CALL_HARD_LIMIT_MAX}). Leave empty for no limit. Separate from the chat limits above.`}
        />
      </fieldset>
      {error && (
        <p
          ref={errorRef}
          role="alert"
          tabIndex={-1}
          className="text-xs outline-none"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          <X size={13} /> Cancel
        </Btn>
        <Btn variant="primary" size="sm" onClick={submit} disabled={saving}>
          {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Save
        </Btn>
      </div>
    </div>
  );
}
