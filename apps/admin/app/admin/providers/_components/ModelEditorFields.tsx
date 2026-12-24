"use client";

import type { DiscoveredModel, DiscoveryError } from "@collhive/types";
import { ChevronDown, Loader2, RefreshCw, Search, X } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";
import { useClient } from "@/lib/client";
import { MAX_OUTPUT_TOKENS_HELPER } from "@/lib/maxOutputTokens";
import { MAX_TOOL_RESULT_HELPER } from "@/lib/maxToolResultSize";
import {
  MODEL_EDITOR_ID_PREFIX,
  MODEL_EDITOR_TABS,
  type ModelEditorTab,
} from "@/lib/modelEditorTabs";
import { DEFAULT_RETRY_DRAFT, type RetryDraft, type RetryErrors } from "@/lib/retrySettings";
import { THINKING_BUDGET_HELPER, type ThinkingBudgetSupport } from "@/lib/thinkingBudget";
import { Input } from "../../_components/Input";
import { TabStrip } from "../../_components/TabStrip";
import { ModelRetrySettings } from "./ModelRetrySettings";

export type ThinkingLevelValue = "off" | "minimal" | "low" | "medium" | "high" | "xhigh" | null;
export type ModalityValue = "image" | "document" | "audio" | "video";

export interface ModelFormState {
  model_identifier: string;
  display_name: string;
  context_window: number | null;
  cost_per_1k_input_tokens: number | null;
  cost_per_1k_output_tokens: number | null;
  thinking_level: ThinkingLevelValue;
  modalities: ModalityValue[];
  /** Max output tokens as typed; empty = the provider's default. */
  max_output_tokens: string;
  /** Max tool result size, characters, as typed; empty = automatic. */
  max_tool_result_chars: string;
  /** Thinking budget, tokens, as typed; empty = the thinking effort alone. */
  thinking_budget_tokens: string;
  /** The five retry settings, the numbers as typed. */
  retry: RetryDraft;
}

export const EMPTY_MODEL_FORM: ModelFormState = {
  model_identifier: "",
  display_name: "",
  context_window: null,
  cost_per_1k_input_tokens: null,
  cost_per_1k_output_tokens: null,
  thinking_level: null,
  modalities: [],
  max_output_tokens: "",
  max_tool_result_chars: "",
  thinking_budget_tokens: "",
  retry: DEFAULT_RETRY_DRAFT,
};

// Audio/Video are disabled until ingestion is wired end-to-end: the
// upload/validation path and attach UI don't accept those media types yet, so
// enabling the flag would do nothing. Image + Document are fully supported.
const MODALITY_OPTIONS: { value: ModalityValue; label: string; disabled?: boolean }[] = [
  { value: "image", label: "Image" },
  { value: "document", label: "Document" },
  { value: "audio", label: "Audio (not yet supported)", disabled: true },
  { value: "video", label: "Video (not yet supported)", disabled: true },
];

function toggleModality(current: ModalityValue[], value: ModalityValue): ModalityValue[] {
  return current.includes(value) ? current.filter((m) => m !== value) : [...current, value];
}

const PREFILL_LABELS = {
  context_window: "Context window",
  max_output_tokens: "Max output tokens",
  cost_per_1k_input_tokens: "Cost / 1k input",
  cost_per_1k_output_tokens: "Cost / 1k output",
} as const;
type PrefillField = keyof typeof PREFILL_LABELS;

/**
 * The limits a discovered model reports written into the form.
 * A value the listing does not carry leaves the form field as it is; every
 * field stays editable before save.
 */
export function prefillFromDiscovered(
  form: ModelFormState,
  m: DiscoveredModel,
  onlyEmpty = false
): { form: ModelFormState; fields: PrefillField[] } {
  const next = { ...form };
  const fields: PrefillField[] = [];
  if (m.context_window != null && !(onlyEmpty && form.context_window != null)) {
    next.context_window = m.context_window;
    fields.push("context_window");
  }
  if (m.max_output_tokens != null && !(onlyEmpty && form.max_output_tokens !== "")) {
    next.max_output_tokens = String(m.max_output_tokens);
    fields.push("max_output_tokens");
  }
  if (m.cost_per_1k_input_tokens != null && !(onlyEmpty && form.cost_per_1k_input_tokens != null)) {
    next.cost_per_1k_input_tokens = Number(m.cost_per_1k_input_tokens);
    fields.push("cost_per_1k_input_tokens");
  }
  if (
    m.cost_per_1k_output_tokens != null &&
    !(onlyEmpty && form.cost_per_1k_output_tokens != null)
  ) {
    next.cost_per_1k_output_tokens = Number(m.cost_per_1k_output_tokens);
    fields.push("cost_per_1k_output_tokens");
  }
  return { form: next, fields };
}

/** "Filled from the provider: A; from CollHive's known-models table: B, C. …" -
 * accurate when the sources are mixed. */
function sourceLine(filled: PrefillField[], knownFields: string[]): string | null {
  const fromKnown = filled.filter((f) => knownFields.includes(f));
  const fromProvider = filled.filter((f) => !knownFields.includes(f));
  const parts: string[] = [];
  if (fromProvider.length > 0) {
    parts.push(`the provider: ${fromProvider.map((f) => PREFILL_LABELS[f]).join(", ")}`);
  }
  if (fromKnown.length > 0) {
    parts.push(
      `${fromProvider.length > 0 ? "from " : ""}CollHive's known-models table: ${fromKnown.map((f) => PREFILL_LABELS[f]).join(", ")}`
    );
  }
  if (parts.length === 0) return null;
  return `Filled from ${parts.join("; ")}. Check them before saving.`;
}

function discoverErrorMessage(err: DiscoveryError): string {
  switch (err.code) {
    case "auth":
      return "API key was rejected. Rotate the key above.";
    case "not_found":
      return "Discovery URL not found. Update it in provider settings.";
    case "network":
      return `Cannot reach provider: ${err.message}`;
    case "shape_unrecognised":
      return "Provider returned an unrecognised format. Try a custom Discovery URL.";
    default:
      return err.message;
  }
}

/**
 * The model editor: four tabs — General, Limits & cost,
 * Reasoning & inputs, Retries — over ONE form (`form`/`onChange`). Every
 * tab panel stays mounted (`hidden` when not selected), so a value survives a
 * tab switch and a field is still reachable by id (the Admin Assistant's
 * `focus_element`) while its tab is not selected. Below, the original note on
 * the field controls for `AddEditModelModal`'s replacement — the design's
 * `InlineEditorBand` wraps `children` in a fixed 220px
 * column (the design's `.editorband`, sized for a
 * single control like the Users page's own "Change role" `Select`), so
 * this multi-field form stacks its controls VERTICALLY within that column
 * rather than the deleted modal's roomy horizontal grid — a real,
 * reported deviation from the design's wide single-row
 * layout (see UX.md), not a primitive change
 * made here. All of `AddEditModelModal`'s real fields survive, including
 * Discover (the original design left it undrawn "for
 * space", not for removal).
 */
export function ModelEditorFields({
  providerId,
  providerKind,
  mode,
  form,
  onChange,
  retryErrors = {},
  thinkingBudget,
  onRefreshFromProvider,
  refreshDisabledReason,
  tab,
  onTabChange,
  errorTabs,
  requiredErrors = {},
  refreshPanel,
}: {
  providerId: string;
  /** The provider's kind: an Ollama pick makes one extra limits lookup. */
  providerKind?: string;
  mode: "add" | "edit";
  form: ModelFormState;
  onChange: (next: ModelFormState) => void;
  /** Inline errors for the retry inputs — the draft's own, and a server refusal's. */
  retryErrors?: RetryErrors;
  /** Whether this model takes a thinking budget; when not, the field is disabled with the reason. */
  thinkingBudget: ThinkingBudgetSupport;
  /** Edit mode: opens "Refresh from provider" for this model. */
  onRefreshFromProvider?: () => void;
  /** Why that button is disabled (e.g. unsaved edits), or undefined when enabled. */
  refreshDisabledReason?: string;
  /** The selected tab. The page owns it: a refused Save selects the first tab with an error. */
  tab: ModelEditorTab;
  onTabChange: (tab: ModelEditorTab) => void;
  /** The tabs that hold a validation error: they carry the error dot. */
  errorTabs: ReadonlySet<ModelEditorTab>;
  /** The required General fields still empty, with their message. */
  requiredErrors?: { model_identifier?: string; display_name?: string };
  /** Edit mode: the "Refresh from provider" panel, shown above the tab strip. */
  refreshPanel?: ReactNode;
}) {
  const client = useClient();
  // The max-output-tokens, tool-result and budget errors show under their own
  // inputs; the retries tab only sees its own.
  const {
    max_output_tokens: tokensError,
    max_tool_result_chars: toolResultError,
    thinking_budget_tokens: budgetError,
    ...retrySectionErrors
  } = retryErrors;
  const [discovering, setDiscovering] = useState(false);
  const [discovered, setDiscovered] = useState<DiscoveredModel[] | null>(null);
  const [discoverError, setDiscoverError] = useState<DiscoveryError | null>(null);
  const [discoverFilter, setDiscoverFilter] = useState("");
  // What the last pick pre-filled (or why it could not).
  const [pickNote, setPickNote] = useState<string | null>(null);
  const [readingLimits, setReadingLimits] = useState(false);
  // The latest form, for a result that arrives after the admin kept typing.
  const formRef = useRef(form);
  formRef.current = form;

  async function discover() {
    setDiscovering(true);
    setDiscovered(null);
    setDiscoverError(null);
    setDiscoverFilter("");
    try {
      const result = await client.admin.discoverProviderModels(providerId);
      if (result.error) {
        setDiscoverError(result.error);
      } else {
        setDiscovered(result.models ?? []);
      }
    } catch (e) {
      setDiscoverError({
        code: "network",
        message: e instanceof Error ? e.message : "Unknown error",
      });
    } finally {
      setDiscovering(false);
    }
  }

  async function pickModel(m: DiscoveredModel) {
    if (m.already_added) return;
    setDiscovered(null);
    setDiscoverError(null);
    setPickNote(null);
    const first = prefillFromDiscovered(
      {
        ...formRef.current,
        model_identifier: m.id,
        display_name: m.display_name ?? formRef.current.display_name,
      },
      m
    );
    onChange(first.form);
    let filled = first.fields;
    let source = m;
    let failure: string | null = null;
    if (providerKind === "ollama") {
      // Ollama's list gives ids only: its context length is one extra call,
      // made for this model alone. What the admin types meanwhile is kept:
      // the result is merged into the LATEST form, empty fields only.
      setReadingLimits(true);
      try {
        const picked = await client.admin.discoverModelLimits(providerId, m.id);
        source = picked;
        if (picked.limits_error) failure = picked.limits_error;
        const second = prefillFromDiscovered(formRef.current, picked, true);
        onChange(second.form);
        filled = [...filled, ...second.fields];
      } catch (e) {
        failure = e instanceof Error ? e.message : "unknown error";
      } finally {
        setReadingLimits(false);
      }
    }
    if (failure) {
      setPickNote(`Could not read this model's limits: ${failure}. Enter them by hand.`);
    } else {
      setPickNote(sourceLine(filled, source.known_fields ?? []));
    }
  }

  const filteredModels = discovered?.filter((m) =>
    discoverFilter
      ? m.id.toLowerCase().includes(discoverFilter.toLowerCase()) ||
        (m.display_name ?? "").toLowerCase().includes(discoverFilter.toLowerCase())
      : true
  );

  return (
    <div className="flex flex-col gap-2">
      {refreshPanel}
      <TabStrip
        aria-label="Model settings"
        idPrefix={MODEL_EDITOR_ID_PREFIX}
        tabs={MODEL_EDITOR_TABS.map((t) => ({ ...t, error: errorTabs.has(t.key) }))}
        selected={tab}
        onSelect={(key) => onTabChange(key as ModelEditorTab)}
      />
      <div
        role="tabpanel"
        id={`${MODEL_EDITOR_ID_PREFIX}-panel-general`}
        aria-labelledby={`${MODEL_EDITOR_ID_PREFIX}-tab-general`}
        hidden={tab !== "general"}
        style={{ display: tab === "general" ? "flex" : "none" }}
        className="flex-col gap-2.5 pt-3"
      >
        <div className="flex flex-col gap-1">
          <Input
            label="Model Identifier"
            id="form-model-identifier"
            className="font-mono"
            value={form.model_identifier}
            onChange={(e) => onChange({ ...form, model_identifier: e.target.value })}
            placeholder="claude-opus-4-5"
            disabled={mode === "edit"}
            error={requiredErrors.model_identifier}
          />
          {mode === "add" && (
            <button
              type="button"
              onClick={discover}
              disabled={discovering}
              className="flex items-center justify-center gap-1.5 py-1 text-[11px] font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
              style={{
                border: "1px solid var(--color-border-dark)",
                color: "var(--color-text-secondary)",
              }}
            >
              {discovering ? (
                <Loader2 size={11} className="animate-spin" />
              ) : (
                <ChevronDown size={11} />
              )}
              Discover
            </button>
          )}
        </div>

        {mode === "edit" && onRefreshFromProvider && (
          <div className="flex flex-col gap-1">
            <button
              type="button"
              data-agent-id="btn-refresh-from-provider"
              onClick={onRefreshFromProvider}
              disabled={refreshDisabledReason !== undefined}
              aria-describedby={refreshDisabledReason ? "refresh-from-provider-reason" : undefined}
              className="flex items-center justify-center gap-1.5 py-1 text-[11px] font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
              style={{
                border: "1px solid var(--color-border-dark)",
                color: "var(--color-text-secondary)",
              }}
            >
              <RefreshCw size={11} />
              Refresh from provider
            </button>
            {refreshDisabledReason && (
              <p
                id="refresh-from-provider-reason"
                className="text-[11px]"
                style={{ color: "var(--color-text-muted)" }}
              >
                {refreshDisabledReason}
              </p>
            )}
          </div>
        )}

        {readingLimits && (
          <p
            role="status"
            className="flex items-center gap-1.5 text-[11px]"
            style={{ color: "var(--color-text-secondary)" }}
          >
            <Loader2 size={11} className="animate-spin" /> Reading this model's limits…
          </p>
        )}

        {pickNote && (
          <p role="status" className="text-[11px]" style={{ color: "var(--color-text-secondary)" }}>
            {pickNote}
          </p>
        )}

        {discoverError && (
          <div
            className="p-2 text-[11px]"
            style={{
              background: "color-mix(in srgb, var(--color-error) 8%, transparent)",
              border: "1px solid color-mix(in srgb, var(--color-error) 25%, transparent)",
              color: "var(--color-error)",
            }}
          >
            {discoverErrorMessage(discoverError)}
          </div>
        )}

        {discovered !== null && (
          <div
            className="overflow-hidden"
            style={{
              background: "var(--color-surface-elevated)",
              border: "1px solid var(--color-border-dark)",
            }}
          >
            <div
              className="flex items-center gap-2 border-b px-2 py-1.5"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <Search size={11} style={{ color: "var(--color-text-muted)" }} />
              <input
                className="flex-1 bg-transparent text-[11px] outline-none"
                style={{ color: "var(--color-text-primary)" }}
                placeholder="Filter…"
                value={discoverFilter}
                onChange={(e) => setDiscoverFilter(e.target.value)}
              />
              <button
                type="button"
                onClick={() => {
                  setDiscovered(null);
                  setDiscoverError(null);
                }}
                style={{ color: "var(--color-text-muted)" }}
              >
                <X size={11} />
              </button>
            </div>
            <div className="max-h-36 overflow-y-auto">
              {filteredModels?.length === 0 ? (
                <p className="px-2 py-1.5 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  No models match.
                </p>
              ) : (
                filteredModels?.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => pickModel(m)}
                    disabled={m.already_added}
                    className="flex w-full flex-col px-2 py-1.5 text-left text-[11px] transition-colors"
                    style={{
                      color: m.already_added
                        ? "var(--color-text-muted)"
                        : "var(--color-text-primary)",
                      opacity: m.already_added ? 0.6 : 1,
                    }}
                  >
                    <span className="font-mono">{m.id}</span>
                    {m.already_added && (
                      <span style={{ color: "var(--color-text-muted)" }}>Already added</span>
                    )}
                  </button>
                ))
              )}
            </div>
          </div>
        )}

        <Input
          label="Display Name"
          id="form-model-display-name"
          value={form.display_name}
          onChange={(e) => onChange({ ...form, display_name: e.target.value })}
          placeholder="Claude Opus 4.5"
          error={requiredErrors.display_name}
        />
      </div>
      <div
        role="tabpanel"
        id={`${MODEL_EDITOR_ID_PREFIX}-panel-limits`}
        aria-labelledby={`${MODEL_EDITOR_ID_PREFIX}-tab-limits`}
        hidden={tab !== "limits"}
        style={{ display: tab === "limits" ? "flex" : "none" }}
        className="flex-col gap-2.5 pt-3"
      >
        <div className="grid grid-cols-2 gap-x-3 gap-y-2.5">
          <Input
            label="Context Window (optional)"
            id="form-model-context"
            value={form.context_window != null ? String(form.context_window) : ""}
            onChange={(e) =>
              onChange({ ...form, context_window: e.target.value ? Number(e.target.value) : null })
            }
            placeholder="200000"
          />
          <Input
            label="Max output tokens (optional)"
            id="form-model-max-output-tokens"
            type="text"
            inputMode="numeric"
            value={form.max_output_tokens}
            onChange={(e) => onChange({ ...form, max_output_tokens: e.target.value })}
            placeholder="Provider default"
            helper={MAX_OUTPUT_TOKENS_HELPER}
            error={tokensError}
          />
          <div className="col-span-2">
            <Input
              label="Max tool result size (optional)"
              id="form-model-max-tool-result-chars"
              type="text"
              inputMode="numeric"
              value={form.max_tool_result_chars}
              onChange={(e) => onChange({ ...form, max_tool_result_chars: e.target.value })}
              placeholder="Automatic"
              helper={MAX_TOOL_RESULT_HELPER}
              error={toolResultError}
            />
          </div>
          <Input
            label="Cost / 1k input ($)"
            id="form-model-cost-input"
            value={
              form.cost_per_1k_input_tokens != null ? String(form.cost_per_1k_input_tokens) : ""
            }
            onChange={(e) =>
              onChange({
                ...form,
                cost_per_1k_input_tokens: e.target.value ? Number(e.target.value) : null,
              })
            }
            placeholder="0.003"
          />
          <Input
            label="Cost / 1k output ($)"
            id="form-model-cost-output"
            value={
              form.cost_per_1k_output_tokens != null ? String(form.cost_per_1k_output_tokens) : ""
            }
            onChange={(e) =>
              onChange({
                ...form,
                cost_per_1k_output_tokens: e.target.value ? Number(e.target.value) : null,
              })
            }
            placeholder="0.015"
          />
        </div>
      </div>
      <div
        role="tabpanel"
        id={`${MODEL_EDITOR_ID_PREFIX}-panel-reasoning`}
        aria-labelledby={`${MODEL_EDITOR_ID_PREFIX}-tab-reasoning`}
        hidden={tab !== "reasoning"}
        style={{ display: tab === "reasoning" ? "flex" : "none" }}
        className="flex-col gap-2.5 pt-3"
      >
        <div className="flex flex-col gap-1">
          <label
            className="text-[11px] font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-secondary)" }}
            htmlFor="form-model-thinking-level"
          >
            Thinking effort
          </label>
          <select
            id="form-model-thinking-level"
            className="text-sm outline-none"
            style={{
              height: 36,
              padding: "0 10px",
              color: "var(--color-text-primary)",
              background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
              border: "1px solid var(--color-border-dark)",
            }}
            value={form.thinking_level ?? ""}
            onChange={(e) =>
              onChange({ ...form, thinking_level: (e.target.value || null) as ThinkingLevelValue })
            }
          >
            <option value="">Default (provider)</option>
            <option value="off">Off</option>
            <option value="minimal">Minimal</option>
            <option value="low">Low</option>
            <option value="medium">Medium</option>
            <option value="high">High</option>
            <option value="xhigh">X-high</option>
          </select>
        </div>
        <Input
          label="Thinking budget (tokens, optional)"
          id="form-model-thinking-budget"
          type="text"
          inputMode="numeric"
          value={thinkingBudget.supported ? form.thinking_budget_tokens : ""}
          onChange={(e) => onChange({ ...form, thinking_budget_tokens: e.target.value })}
          placeholder="Thinking effort only"
          disabled={!thinkingBudget.supported}
          helper={thinkingBudget.supported ? THINKING_BUDGET_HELPER : thinkingBudget.reason}
          error={thinkingBudget.supported ? budgetError : undefined}
        />
        <div className="flex flex-col gap-1">
          <span
            className="text-[11px] font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-secondary)" }}
          >
            Modalities
          </span>
          <div className="flex flex-col gap-1">
            {MODALITY_OPTIONS.map(({ value, label, disabled }) => (
              <label
                key={value}
                className={`flex items-center gap-2 text-xs ${disabled ? "cursor-not-allowed" : "cursor-pointer"}`}
                style={{
                  color: disabled
                    ? "color-mix(in srgb, var(--color-text-primary) 40%, transparent)"
                    : "var(--color-text-primary)",
                }}
              >
                <input
                  type="checkbox"
                  disabled={disabled}
                  checked={form.modalities.includes(value)}
                  onChange={() =>
                    onChange({ ...form, modalities: toggleModality(form.modalities, value) })
                  }
                  className="h-3.5 w-3.5 disabled:cursor-not-allowed"
                  style={{ accentColor: "var(--color-warm-authority)" }}
                />
                {label}
              </label>
            ))}
          </div>
        </div>
      </div>
      <div
        role="tabpanel"
        id={`${MODEL_EDITOR_ID_PREFIX}-panel-retries`}
        aria-labelledby={`${MODEL_EDITOR_ID_PREFIX}-tab-retries`}
        hidden={tab !== "retries"}
        style={{ display: tab === "retries" ? "flex" : "none" }}
        className="flex-col gap-2.5 pt-3"
      >
        <ModelRetrySettings
          draft={form.retry}
          errors={retrySectionErrors}
          onChange={(retry) => onChange({ ...form, retry })}
        />
      </div>
    </div>
  );
}
