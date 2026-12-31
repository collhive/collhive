"use client";

import type {
  ModelResponse,
  ProviderPatch,
  ProviderResponse,
  ProviderTestResult,
} from "@collhive/types";
import { CheckCircle2, Cpu, Loader2, Plus, RefreshCw, Save, XCircle } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { InlineEditorBand } from "@/app/admin/_components/InlineEditorBand";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Input } from "@/app/admin/_components/Input";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import type { RowMenuItem } from "@/app/admin/_components/RowMenu";
import { rowMenuTriggerId } from "@/app/admin/_components/RowMenu";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { invalidateAllChains } from "@/hooks/useAllChains";
import { invalidateAllModels } from "@/hooks/useAllModels";
import { useLocalStorage } from "@/hooks/useLocalStorage";
import { useClient } from "@/lib/client";
import {
  maxOutputTokensCreateBody,
  maxOutputTokensDraftOf,
  maxOutputTokensPatchBody,
  validateMaxOutputTokens,
} from "@/lib/maxOutputTokens";
import {
  maxToolResultCreateBody,
  maxToolResultDraftOf,
  maxToolResultPatchBody,
  validateMaxToolResult,
} from "@/lib/maxToolResultSize";
import {
  firstTabWithError,
  MODEL_EDITOR_ID_PREFIX,
  type ModelEditorTab,
  tabsWithErrors,
} from "@/lib/modelEditorTabs";
import {
  isUnreadable422,
  type RetryErrors,
  retryCountLabel,
  retryCreateBody,
  retryDraftOf,
  retryPatchBody,
  retrySettingErrorOf,
  VALIDATION_LIST_TEXT,
  validateRetryDraft,
} from "@/lib/retrySettings";
import {
  thinkingBudgetCreateBody,
  thinkingBudgetDraftOf,
  thinkingBudgetPatchBody,
  thinkingBudgetSupportOf,
  validateThinkingBudget,
} from "@/lib/thinkingBudget";
import {
  EMPTY_MODEL_FORM,
  ModelEditorFields,
  type ModelFormState,
} from "./_components/ModelEditorFields";
import { ModelRefreshPanel } from "./_components/ModelRefreshPanel";
import { ProviderDetailsFields } from "./_components/ProviderDetailsFields";
import { useProviderKinds } from "./_components/providerKinds";
import { RemoveModelModal } from "./_components/RemoveModelModal";
import { RemoveProviderModal } from "./_components/RemoveProviderModal";

/** The model band opens with focus on its first editable field: the identifier
 * in Add, the display name in Edit (the identifier is locked there). */
const BAND_INITIAL_FOCUS = "#form-model-identifier:not([disabled]), #form-model-display-name";

/** A model or provider write changes the page-wide shared picker lists
 *every model label, and every chain's members and
 * usable flags. */
function invalidatePickerLists() {
  invalidateAllModels();
  invalidateAllChains();
}

function fromModel(model: ModelResponse): ModelFormState {
  return {
    model_identifier: model.model_identifier,
    display_name: model.display_name,
    context_window: model.context_window ?? null,
    cost_per_1k_input_tokens:
      model.cost_per_1k_input_tokens != null ? Number(model.cost_per_1k_input_tokens) : null,
    cost_per_1k_output_tokens:
      model.cost_per_1k_output_tokens != null ? Number(model.cost_per_1k_output_tokens) : null,
    thinking_level: (model.thinking_level as ModelFormState["thinking_level"]) ?? null,
    modalities: (model.modalities ?? []) as ModelFormState["modalities"],
    max_output_tokens: maxOutputTokensDraftOf(model),
    max_tool_result_chars: maxToolResultDraftOf(model),
    thinking_budget_tokens: thinkingBudgetDraftOf(model),
    retry: retryDraftOf(model),
  };
}

/**
 * Providers (migrated onto the shared primitives). Provider cards keep
 * their pre-existing shape (unchanged by the design); `AddProviderModal` ->
 * route `/admin/providers/new`; rotate key (`window.prompt`) -> a guarded
 * inline Change pattern (masked value, Change -> an `InlinePanel` with a
 * New Key field, Cancel/Save); the per-provider Models table moves onto
 * `DataTable` (a kebab `RowMenu` replaces the old bare Edit/Remove icon
 * pair); `AddEditModelModal` -> `InlineEditorBand` (add renders above the
 * table, edit renders under the row); `RemoveProviderModal`/
 * `RemoveModelModal` stay — plain yes/no confirms with a 409-blockers body.
 * Name / Base URL / Org ID are editable after creation in the detail's
 * "Provider" block (`ProviderDetailsFields`), above the Model
 * Discovery URL block and in the same inline-Save shape.
 */
export default function ProvidersPage() {
  const client = useClient();
  const router = useRouter();
  const [providers, setProviders] = useState<ProviderResponse[]>([]);
  // Kind labels for the cards and the Provider block.
  const { kinds } = useProviderKinds();
  const kindLabel = (p: ProviderResponse) => kinds?.find((k) => k.kind === p.kind)?.label ?? p.kind;
  const [selected, setSelected] = useState<ProviderResponse | null>(null);
  const [models, setModels] = useState<ModelResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [removing, setRemoving] = useState<ProviderResponse | null>(null);
  const [removeModelTarget, setRemoveModelTarget] = useState<ModelResponse | null>(null);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ProviderTestResult | null>(null);
  // After a Base URL change the Provider block shows a "run Test"
  // hint; running Test (or selecting another provider) clears it.
  const [showTestHint, setShowTestHint] = useState(false);
  const [discoveryUrlDraft, setDiscoveryUrlDraft] = useState<string>("");
  const [savingDiscoveryUrl, setSavingDiscoveryUrl] = useState(false);
  const [showDisabled, setShowDisabled] = useLocalStorage(
    "collhive.providers.show_disabled",
    false
  );

  // Guarded inline "Change" — rotate the API key (was `window.prompt`).
  const [changingKey, setChangingKey] = useState(false);
  const [keyDraft, setKeyDraft] = useState("");
  const [savingKey, setSavingKey] = useState(false);
  const [keyError, setKeyError] = useState<string | null>(null);
  // A counter, not a
  // boolean or a setTimeout. saveKey calls
  // closeChangeKey from an async continuation AFTER await, so a
  // setTimeout(0) scheduled there can fire before React's concurrent
  // renderer has actually committed changingKey=false in a real browser
  // (measured landing on <body> in Chromium; the unit test only passed
  // because RTL's act() flushes synchronously, which isn't how a real
  // browser schedules this). A useEffect keyed on this counter is
  // deterministic regardless of WHERE closeChangeKey is called from:
  // effects run strictly after the commit that applies the SAME state
  // update, so by the time this effect runs, btn-rotate-key is
  // guaranteed back in the DOM. Incrementing (not toggling a boolean)
  // so two closes in a row are two distinct dependency changes.
  const [focusChangeKeyTrigger, setFocusChangeKeyTrigger] = useState(0);

  // Add/edit model — `InlineEditorBand`. `null` mode means neither is open.
  const [modelBandMode, setModelBandMode] = useState<"add" | "edit" | null>(null);
  const [modelBandTarget, setModelBandTarget] = useState<ModelResponse | null>(null);
  const [modelForm, setModelForm] = useState<ModelFormState>(EMPTY_MODEL_FORM);
  const [savingModel, setSavingModel] = useState(false);
  const [modelError, setModelError] = useState<string | null>(null);
  // A server refusal of one retry setting, shown under the
  // input its `field` names until the form changes again.
  const [retryServerErrors, setRetryServerErrors] = useState<RetryErrors>({});
  // The band's selected tab (opens on General) and a counter
  // that asks the band to focus its first invalid field once the tab shows.
  const [modelTab, setModelTab] = useState<ModelEditorTab>("general");
  const [focusInvalidKey, setFocusInvalidKey] = useState(0);

  // The "Refresh from provider" / "Refresh all models" panel.
  // `modelIds` null = every model of the provider (the panel sits above the
  // table); one id = that model's refresh, shown at the top of ITS edit band.
  // `key` remounts the panel when the target changes.
  const [refreshTarget, setRefreshTarget] = useState<{
    key: number;
    modelIds: string[] | null;
  } | null>(null);

  // Tracks the currently-selected provider id outside of React state so
  // `load()` can resolve `next` synchronously instead of reading it out of a
  // `setState` updater's side effect — React does not guarantee that updater
  // runs before the statements that follow it (it
  // doesn't here, because `setProviders` above already dirtied the fiber, so
  // `next` was still `list[0]` when `setDiscoveryUrlDraft`/`loadModels` read
  // it, even with a real second provider selected).
  const selectedIdRef = useRef<string | null>(null);
  useEffect(() => {
    selectedIdRef.current = selected?.id ?? null;
  }, [selected]);

  const loadModels = useCallback(
    async (providerId: string) => {
      const m = await client.admin.listModels(providerId);
      setModels(m);
    },
    [client]
  );

  const load = useCallback(async () => {
    // The page-wide shared picker lists are stale
    // whenever this page (re)loads — e.g. after an Admin Assistant write.
    invalidatePickerLists();
    const list = await client.admin.listProviders();
    setProviders(list);
    if (list.length === 0) return;
    const currentId = selectedIdRef.current;
    const next = currentId ? (list.find((p) => p.id === currentId) ?? list[0]) : list[0];
    setSelected(next);
    setDiscoveryUrlDraft(next.model_discovery_url ?? "");
    await loadModels(next.id);
  }, [client, loadModels]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  // The assistant's create-model flow navigates here on success; when we are
  // ALREADY on this route that navigation is a no-op, so reload on the
  // broadcast instead (see hooks/useAgentNavigateReload.ts).
  useAgentNavigateReload(load);

  async function selectProvider(p: ProviderResponse) {
    setSelected(p);
    setTestResult(null);
    setShowTestHint(false);
    setDiscoveryUrlDraft(p.model_discovery_url ?? "");
    setChangingKey(false);
    setModelBandMode(null);
    setRefreshTarget(null);
    await loadModels(p.id).catch(() => {});
  }

  async function saveDiscoveryUrl() {
    if (!selected) return;
    setSavingDiscoveryUrl(true);
    try {
      const updated = await client.admin.patchProvider(selected.id, {
        model_discovery_url: discoveryUrlDraft || null,
      });
      setProviders((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
      setSelected(updated);
    } finally {
      setSavingDiscoveryUrl(false);
    }
  }

  // The "Provider" block (Name / Base URL / Org ID) saved. The
  // card list, the detail header and the discovery-URL placeholder all read
  // `providers`/`selected`, so swapping in the response updates all three.
  // The discovery-URL draft, the key and the models are left alone; a test
  // result from before a Base URL change no longer describes the provider,
  // so it is cleared (the block itself shows a "run Test" hint).
  function onProviderDetailsSaved(updated: ProviderResponse, patch: ProviderPatch) {
    setProviders((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
    setSelected(updated);
    invalidatePickerLists();
    if (patch.base_url !== undefined) {
      setTestResult(null);
      setShowTestHint(true);
    }
  }

  async function testConnection(id: string) {
    setTesting(true);
    setTestResult(null);
    try {
      const r = await client.admin.testProvider(id);
      setTestResult(r);
    } finally {
      setTesting(false);
      setShowTestHint(false);
    }
  }

  async function toggleProvider(p: ProviderResponse) {
    const updated = p.enabled
      ? await client.admin.disableProvider(p.id).catch(() => p)
      : await client.admin.enableProvider(p.id).catch(() => p);
    setProviders((prev) => prev.map((x) => (x.id === p.id ? updated : x)));
    if (selected?.id === p.id) setSelected(updated);
    invalidatePickerLists();
  }

  function openChangeKey() {
    setKeyDraft("");
    setKeyError(null);
    setChangingKey(true);
  }

  function closeChangeKey() {
    // No setTimeout (see the focusChangeKeyTrigger state comment above for why): the
    // API-Key block renders the "Change" button and the InlinePanel as
    // mutually exclusive branches of one ternary -- while `changingKey`
    // is still true here, `btn-rotate-key` does not exist in the DOM
    // yet. The dedicated useEffect below runs once React has actually
    // committed this state change, at which point the button is back,
    // regardless of whether this function was called synchronously (a
    // plain click) or from an async continuation after `await` (saveKey).
    setChangingKey(false);
    setFocusChangeKeyTrigger((n) => n + 1);
  }

  // Runs strictly after the render that commits `changingKey=false` --
  // see closeChangeKey's own comment. Skips the initial mount (trigger
  // still 0, nothing to restore focus to yet).
  useEffect(() => {
    if (focusChangeKeyTrigger === 0) return;
    document.getElementById("btn-rotate-key")?.focus();
  }, [focusChangeKeyTrigger]);

  async function saveKey() {
    if (!selected || !keyDraft.trim()) return;
    setSavingKey(true);
    setKeyError(null);
    try {
      const updated = await client.admin.rotateProviderKey(selected.id, { api_key: keyDraft });
      setProviders((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
      setSelected(updated);
      closeChangeKey();
    } catch (e) {
      setKeyError(e instanceof Error ? e.message : "Failed to rotate key");
    } finally {
      setSavingKey(false);
    }
  }

  async function toggleModelEnabled(m: ModelResponse) {
    if (!selected) return;
    const updated = m.enabled
      ? await client.admin.disableModel(selected.id, m.id).catch(() => m)
      : await client.admin.enableModel(selected.id, m.id).catch(() => m);
    setModels((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
    invalidatePickerLists();
  }

  /** A model's own refresh panel lives in its band: leaving the band (cancel,
   * save, another band) drops it, while "Refresh all models" is untouched. */
  function dropBandRefresh() {
    setRefreshTarget((prev) => (prev?.modelIds === null ? prev : null));
  }

  function openAddModel() {
    dropBandRefresh();
    setModelTab("general");
    setModelForm(EMPTY_MODEL_FORM);
    setModelError(null);
    setRetryServerErrors({});
    setModelBandTarget(null);
    setModelBandMode("add");
  }

  /** Returns focus to whatever opened the band — the row's own kebab
   * trigger for edit, the "Add model" button for add (the `rowMenuTriggerId` convention). */
  function focusModelBandOpener() {
    if (modelBandMode === "edit" && modelBandTarget) {
      document.getElementById(rowMenuTriggerId(`model-${modelBandTarget.id}`))?.focus();
    } else {
      document.getElementById("btn-add-model")?.focus();
    }
  }

  function openEditModel(m: ModelResponse) {
    dropBandRefresh();
    setModelTab("general");
    setModelForm(fromModel(m));
    setModelError(null);
    setRetryServerErrors({});
    setModelBandTarget(m);
    setModelBandMode("edit");
  }

  // The edit band's current state, for `reloadAfterRefresh` (called from the
  // refresh panel after an await).
  const bandRef = useRef({ mode: modelBandMode, target: modelBandTarget });
  bandRef.current = { mode: modelBandMode, target: modelBandTarget };

  /** After a refresh was applied: reload the models, and when the edit band is
   * open on a refreshed model, re-seed it from the saved row - otherwise the
   * next Save would send the band's stale values back over the refresh. */
  async function reloadAfterRefresh(providerId: string, refused: boolean) {
    invalidatePickerLists();
    try {
      const fresh = await client.admin.listModels(providerId);
      setModels(fresh);
      const { mode, target } = bandRef.current;
      if (mode === "edit" && target) {
        const row = fresh.find((m) => m.id === target.id);
        if (row) {
          setModelBandTarget(row);
          setModelForm(fromModel(row));
          setModelError(null);
          setRetryServerErrors({});
          // The band stays open on the saved values and the panel closes - unless a model was refused: that message is the panel's.
          if (!refused) dropBandRefresh();
        }
      }
    } catch {
      /* the list stays as it was; the next load shows the saved values */
    }
  }

  function openRefresh(modelIds: string[] | null) {
    setRefreshTarget((prev) => ({ key: (prev?.key ?? 0) + 1, modelIds }));
  }

  /** One model's refresh (the row menu's entry and the band's own button):
   * opens that model's edit band first when it is not the open one. */
  function refreshModel(m: ModelResponse) {
    if (!(modelBandMode === "edit" && modelBandTarget?.id === m.id)) openEditModel(m);
    openRefresh([m.id]);
  }

  function closeBandRefresh() {
    setRefreshTarget(null);
    // The panel took focus with it: back to the band's own button.
    setTimeout(
      () =>
        document.querySelector<HTMLElement>('[data-agent-id="btn-refresh-from-provider"]')?.focus(),
      0
    );
  }

  function cancelModelBand() {
    dropBandRefresh();
    focusModelBandOpener();
    setModelBandMode(null);
    setModelBandTarget(null);
  }

  // `InlineEditorBand`'s `dirty` prop
  // (see this file's module doc) makes Escape a no-op
  // once real typed content would be lost, instead of always cancelling.
  // Compared against the band's own starting point — the target model's
  // current values on edit, the empty form on add.
  const modelFormDirty =
    JSON.stringify(modelForm) !==
    JSON.stringify(
      modelBandMode === "edit" && modelBandTarget ? fromModel(modelBandTarget) : EMPTY_MODEL_FORM
    );

  function changeModelForm(next: ModelFormState) {
    setModelForm(next);
    setRetryServerErrors({});
  }

  // The retry inputs' own range checks block Save; a server
  // refusal shows beside them.
  const retryDraftErrors = validateRetryDraft(modelForm.retry);
  // Whether the model takes a thinking budget — an existing
  // model's own flag from the server, a new one's from its provider kind.
  const thinkingBudget = thinkingBudgetSupportOf(
    modelBandMode,
    modelBandTarget,
    kinds?.find((k) => k.kind === selected?.kind)
  );
  const budgetErrors = validateThinkingBudget(modelForm.thinking_budget_tokens, {
    support: thinkingBudget,
    thinkingLevel: modelForm.thinking_level,
    maxOutputTokens: modelForm.max_output_tokens,
    anthropic: selected?.kind === "anthropic",
  });
  const retryDraftInvalid =
    Object.keys(retryDraftErrors).length > 0 ||
    validateMaxOutputTokens(modelForm.max_output_tokens) !== undefined ||
    validateMaxToolResult(modelForm.max_tool_result_chars) !== undefined ||
    Object.keys(budgetErrors).length > 0;
  const maxTokensError = validateMaxOutputTokens(modelForm.max_output_tokens);
  const maxToolResultError = validateMaxToolResult(modelForm.max_tool_result_chars);
  const retryErrors: RetryErrors = {
    ...retryDraftErrors,
    ...(maxTokensError ? { max_output_tokens: maxTokensError } : {}),
    ...budgetErrors,
    ...(maxToolResultError ? { max_tool_result_chars: maxToolResultError } : {}),
    ...retryServerErrors,
  };
  // A server refusal of the thinking budget while the field is unsupported
  // (disabled, its input shows the reason instead): its message goes to the
  // band's error line so it is not lost, and it marks no tab.
  const hiddenBudgetError = !thinkingBudget.supported
    ? retryErrors.thinking_budget_tokens
    : undefined;
  if (hiddenBudgetError) delete retryErrors.thinking_budget_tokens;

  // A required General field still empty counts as an error on
  // that tab once the admin has started typing (a fresh Add band is not red).
  const requiredErrors =
    modelFormDirty && modelBandMode !== null
      ? {
          ...(modelBandMode === "add" && !modelForm.model_identifier
            ? { model_identifier: "Required." }
            : {}),
          ...(!modelForm.display_name ? { display_name: "Required." } : {}),
        }
      : {};
  const errorTabs = tabsWithErrors(retryErrors, Object.keys(requiredErrors).length > 0);

  /** Selects the first tab that holds an error and asks for focus on its first invalid field. */
  function revealFirstError(tabs: ReadonlySet<ModelEditorTab>) {
    const first = firstTabWithError(tabs);
    if (!first) return;
    setModelTab(first);
    setFocusInvalidKey((k) => k + 1);
  }

  // After the tab is shown, the first invalid field on it takes focus.
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs only when a refused Save asks (the counter), never on a later tab or error change.
  useEffect(() => {
    if (focusInvalidKey === 0) return;
    document
      .querySelector<HTMLElement>(
        `#${MODEL_EDITOR_ID_PREFIX}-panel-${modelTab} [aria-invalid="true"]`
      )
      ?.focus();
  }, [focusInvalidKey]);

  async function saveModelBand() {
    if (!selected) return;
    if (retryDraftInvalid) {
      revealFirstError(errorTabs);
      return;
    }
    if (!modelForm.display_name || (modelBandMode === "add" && !modelForm.model_identifier)) {
      revealFirstError(new Set<ModelEditorTab>(["general"]));
      setModelError(
        modelBandMode === "add"
          ? "Model identifier and display name are required."
          : "Display name is required."
      );
      return;
    }
    setSavingModel(true);
    setModelError(null);
    try {
      if (modelBandMode === "add") {
        const created = await client.admin.createModel(selected.id, {
          model_identifier: modelForm.model_identifier,
          display_name: modelForm.display_name,
          context_window: modelForm.context_window ?? undefined,
          cost_per_1k_input_tokens: modelForm.cost_per_1k_input_tokens ?? undefined,
          cost_per_1k_output_tokens: modelForm.cost_per_1k_output_tokens ?? undefined,
          thinking_level: modelForm.thinking_level ?? undefined,
          modalities: modelForm.modalities,
          ...maxOutputTokensCreateBody(modelForm.max_output_tokens),
          ...maxToolResultCreateBody(modelForm.max_tool_result_chars),
          ...thinkingBudgetCreateBody(modelForm.thinking_budget_tokens, thinkingBudget),
          ...retryCreateBody(modelForm.retry),
        });
        setModels((prev) => [...prev, created]);
      } else if (modelBandTarget) {
        const updated = await client.admin.patchModel(selected.id, modelBandTarget.id, {
          display_name: modelForm.display_name,
          context_window: modelForm.context_window ?? undefined,
          cost_per_1k_input_tokens: modelForm.cost_per_1k_input_tokens ?? undefined,
          cost_per_1k_output_tokens: modelForm.cost_per_1k_output_tokens ?? undefined,
          thinking_level: modelForm.thinking_level,
          modalities: modelForm.modalities,
          ...maxOutputTokensPatchBody(modelForm.max_output_tokens, modelBandTarget),
          ...maxToolResultPatchBody(modelForm.max_tool_result_chars, modelBandTarget),
          ...thinkingBudgetPatchBody(
            modelForm.thinking_budget_tokens,
            modelBandTarget,
            thinkingBudget
          ),
          ...retryPatchBody(modelForm.retry, modelBandTarget),
        });
        setModels((prev) => prev.map((m) => (m.id === updated.id ? updated : m)));
      }
      invalidatePickerLists();
      dropBandRefresh();
      focusModelBandOpener();
      setModelBandMode(null);
      setModelBandTarget(null);
    } catch (e) {
      // A 422 comes in two shapes: a refused retry value is a
      // `detail` OBJECT naming its field; a type or enum error is FastAPI's
      // `detail` LIST. Told apart by shape, never by the message text; any
      // other structured 422 gets the same generic line as the list.
      const refusal = retrySettingErrorOf(e);
      if (refusal) {
        setRetryServerErrors(refusal);
        revealFirstError(tabsWithErrors(refusal, false));
        return;
      }
      if (isUnreadable422(e)) {
        setModelError(VALIDATION_LIST_TEXT);
        return;
      }
      setModelError(
        e instanceof Error
          ? e.message
          : `Failed to ${modelBandMode === "add" ? "add" : "save"} model`
      );
    } finally {
      setSavingModel(false);
    }
  }

  const disabledCount = providers.filter((p) => !p.enabled).length;
  const visibleProviders = showDisabled ? providers : providers.filter((p) => p.enabled);

  const modelColumns: DataTableColumn<ModelResponse>[] = [
    {
      key: "identifier",
      header: "Identifier",
      className: "font-mono text-sm text-[var(--color-text-primary)]",
      // Bare `data-agent-id={m.id}` (the admin-agent focus target
      // for llm_models_write) lives on this inner span, not on DataTable's
      // own row `data-agent-id` — that element carries no `tabIndex`, so
      // `.focus()` is a silent no-op on it. `getRowId` below returns a
      // prefixed string for exactly this reason, so this stays the only
      // element matching the bare-id selector. DataTable is a shared
      // primitive out of this file's scope to change. If every DataTable
      // row that carries a `data-agent-id` took `tabIndex={-1}`, this
      // file's `getRowId` could go back to the bare id and this
      // workaround could be deleted; switching to the bare id without
      // that would collide with DataTable's own row `data-agent-id`
      // and BREAK focus_element today, since `document.querySelector`
      // returns the first, non-focusable match in document order — see
      // UX.md for the fuller note).
      render: (m) => (
        <span data-agent-id={m.id} tabIndex={-1}>
          {m.model_identifier}
        </span>
      ),
    },
    { key: "display_name", header: "Display Name", render: (m) => m.display_name },
    {
      key: "context",
      header: "Context",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (m) => (m.context_window != null ? `${(m.context_window / 1000).toFixed(0)}k` : "—"),
    },
    {
      key: "cost",
      header: "Cost/1k",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (m) => (m.cost_per_1k_input_tokens != null ? `$${m.cost_per_1k_input_tokens}` : "—"),
    },
    {
      // Each model's own retry count, so a model that deviates
      // from the default stands out.
      key: "retries",
      header: "Retries",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (m) => retryCountLabel(m.max_retries),
    },
    {
      key: "enabled",
      header: "Enabled",
      render: (m) => (
        <button
          type="button"
          onClick={() => toggleModelEnabled(m)}
          className="relative h-5 w-9 rounded-full transition-colors"
          style={{
            background: m.enabled
              ? "var(--color-warm-authority)"
              : "color-mix(in srgb, var(--color-text-primary) 10%, transparent)",
          }}
        >
          <span
            className="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform"
            style={{ transform: m.enabled ? "translateX(17px)" : "translateX(2px)" }}
          />
        </button>
      ),
    },
  ];

  // A refresh opens (or re-seeds) a model's edit band, replacing whatever the
  // open band holds, so while a band (Add or Edit) has unsaved edits EVERY
  // refresh entry point is blocked, with one reason.
  const refreshBlockedReason =
    modelBandMode !== null && modelFormDirty
      ? "Save or cancel your edits before refreshing."
      : undefined;
  // An apply re-seeds the open edit band: blocked while it holds edits (typed
  // after the panel opened).
  const applyBlockedReason =
    modelBandMode === "edit" && modelFormDirty
      ? "Save or cancel your edits before applying."
      : undefined;

  function modelRowMenu(m: ModelResponse): RowMenuItem[] {
    return [
      { label: "Edit", dataAgentId: `model-edit-${m.id}`, onSelect: () => openEditModel(m) },
      {
        label: "Refresh from provider",
        dataAgentId: `model-refresh-${m.id}`,
        onSelect: () => refreshModel(m),
        disabled: refreshBlockedReason !== undefined,
        disabledReason: refreshBlockedReason,
      },
      {
        label: "Remove",
        dataAgentId: `model-remove-${m.id}`,
        danger: true,
        onSelect: () => setRemoveModelTarget(m),
      },
    ];
  }

  function renderModelBelowRow(m: ModelResponse) {
    if (modelBandMode !== "edit" || modelBandTarget?.id !== m.id || !selected) return null;
    return (
      <InlineEditorBand
        onCancel={cancelModelBand}
        onSave={saveModelBand}
        saving={savingModel}
        saveDisabled={!modelForm.display_name || retryDraftInvalid}
        dirty={modelFormDirty}
        wide
        initialFocusSelector={BAND_INITIAL_FOCUS}
      >
        <ModelEditorFields
          providerId={selected.id}
          providerKind={selected.kind}
          mode="edit"
          form={modelForm}
          onChange={changeModelForm}
          retryErrors={retryErrors}
          thinkingBudget={thinkingBudget}
          onRefreshFromProvider={() => refreshModel(m)}
          refreshDisabledReason={refreshBlockedReason}
          tab={modelTab}
          onTabChange={setModelTab}
          errorTabs={errorTabs}
          requiredErrors={requiredErrors}
          refreshPanel={
            refreshTarget?.modelIds?.length === 1 && refreshTarget.modelIds[0] === m.id ? (
              <ModelRefreshPanel
                key={refreshTarget.key}
                providerId={selected.id}
                modelIds={refreshTarget.modelIds}
                title="Refresh from provider"
                embedded
                applyDisabledReason={applyBlockedReason}
                onClose={closeBandRefresh}
                onApplied={(result) =>
                  void reloadAfterRefresh(
                    selected.id,
                    result.models.some((o) => o.status === "refused")
                  )
                }
              />
            ) : undefined
          }
        />
        {(modelError ?? hiddenBudgetError) && (
          <p className="mt-2 text-xs" style={{ color: "var(--color-error)" }}>
            {modelError ?? hiddenBudgetError}
          </p>
        )}
      </InlineEditorBand>
    );
  }

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <div className="mb-8">
        <PageHeader
          title="Providers"
          description="Manage LLM providers and model availability"
          actions={
            <Btn
              data-agent-id="btn-add-provider"
              icon={<Plus size={13} />}
              onClick={() => router.push("/admin/providers/new")}
            >
              Add Provider
            </Btn>
          }
        />
      </div>

      {loading ? (
        <div className="flex flex-1 items-center justify-center">
          <Loader2
            size={24}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        </div>
      ) : providers.length === 0 ? (
        <div
          className="flex flex-1 flex-col items-center justify-center gap-4"
          style={{ color: "var(--color-text-muted)" }}
        >
          <Cpu size={40} />
          <p className="text-sm">No providers yet.</p>
          <Btn onClick={() => router.push("/admin/providers/new")}>
            <Plus size={14} /> Add Provider
          </Btn>
        </div>
      ) : (
        <div className="space-y-6">
          {disabledCount > 0 && (
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setShowDisabled(!showDisabled)}
                className="relative h-5 w-9 rounded-full transition-colors"
                style={{
                  background: showDisabled
                    ? "var(--color-warm-authority)"
                    : "color-mix(in srgb, var(--color-text-primary) 10%, transparent)",
                }}
                aria-pressed={showDisabled}
              >
                <span
                  className="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform"
                  style={{ transform: showDisabled ? "translateX(17px)" : "translateX(2px)" }}
                />
              </button>
              <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                Show {disabledCount} disabled provider{disabledCount !== 1 ? "s" : ""}
              </span>
            </div>
          )}
          <div className="grid grid-cols-3 gap-4">
            {visibleProviders.map((p) => {
              return (
                // biome-ignore lint/a11y/useSemanticElements: card contains a nested <button> (toggle), so a <button> wrapper would be invalid HTML
                <div
                  key={p.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => selectProvider(p)}
                  onKeyDown={(e) => e.key === "Enter" && selectProvider(p)}
                  className="border p-5 text-left transition-all cursor-pointer"
                  style={{
                    background:
                      selected?.id === p.id
                        ? "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)"
                        : "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
                    borderColor:
                      selected?.id === p.id
                        ? "var(--color-border-accent)"
                        : "var(--color-border-dark)",
                  }}
                >
                  <div className="mb-3 flex items-start justify-between">
                    <div
                      className="flex h-8 w-8 items-center justify-center"
                      style={{
                        background: "color-mix(in srgb, var(--color-text-primary) 8%, transparent)",
                      }}
                    >
                      <Cpu size={16} style={{ color: "var(--color-accent-text)" }} />
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          setRemoving(p);
                        }}
                        className="transition-colors"
                        style={{ color: "var(--color-text-muted)" }}
                        aria-label={`Remove ${p.name}`}
                        data-agent-id="btn-remove-provider"
                      >
                        <XCircle size={14} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleProvider(p);
                        }}
                        className="relative h-5 w-9 rounded-full transition-colors"
                        style={{
                          background: p.enabled
                            ? "var(--color-warm-authority)"
                            : "color-mix(in srgb, var(--color-text-primary) 10%, transparent)",
                        }}
                      >
                        <span
                          className="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform"
                          style={{ transform: p.enabled ? "translateX(17px)" : "translateX(2px)" }}
                        />
                      </button>
                    </div>
                  </div>
                  <p className="text-sm font-semibold text-[var(--color-text-primary)]">{p.name}</p>
                  <p
                    className="mt-0.5 text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                    data-agent-id="provider-card-kind"
                  >
                    {kindLabel(p)}
                  </p>
                  <p
                    className="mt-0.5 font-mono text-xs truncate"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    {p.base_url}
                  </p>
                  <div className="mt-3">
                    {p.enabled ? (
                      <span
                        className="flex items-center gap-1.5 text-xs"
                        style={{ color: "var(--color-success)" }}
                      >
                        <CheckCircle2 size={12} /> Connected
                      </span>
                    ) : (
                      <span
                        className="flex items-center gap-1.5 text-xs"
                        style={{ color: "var(--color-text-muted)" }}
                      >
                        <XCircle size={12} /> Disabled
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {selected && (
            <div
              className="border p-6"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                borderColor: "var(--color-border-dark)",
              }}
            >
              <div className="mb-4 flex items-center justify-between">
                <h2 className="text-base font-semibold text-[var(--color-text-primary)]">
                  {selected.name}
                </h2>
                <button
                  type="button"
                  data-agent-id="btn-test-provider"
                  onClick={() => testConnection(selected.id)}
                  disabled={testing}
                  className="flex items-center gap-1.5 border px-3 py-1.5 text-xs font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
                  style={{
                    border: "1px solid var(--color-border-dark)",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  {testing ? (
                    <Loader2 size={12} className="animate-spin" />
                  ) : (
                    <CheckCircle2 size={12} />
                  )}
                  Test
                </button>
              </div>

              {testResult && (
                <div className="mb-4">
                  {testResult.reachable ? (
                    <span
                      className="flex items-center gap-1.5 text-xs"
                      style={{ color: "var(--color-success)" }}
                    >
                      <CheckCircle2 size={13} /> Reachable{" "}
                      {testResult.latency_ms != null ? `(${testResult.latency_ms}ms)` : ""}
                    </span>
                  ) : (
                    <span
                      className="flex items-center gap-1.5 text-xs"
                      style={{ color: "var(--color-error)" }}
                    >
                      <XCircle size={13} /> {testResult.error ?? "Unreachable"}
                    </span>
                  )}
                </div>
              )}

              <div
                className="mb-4 border-t pt-4"
                style={{ borderColor: "var(--color-border-dark)" }}
              >
                <p
                  className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  API Key
                </p>
                {!changingKey ? (
                  <div className="flex max-w-[520px] items-center gap-2">
                    <code
                      className="min-w-0 flex-1 truncate font-mono text-sm"
                      style={{
                        height: 36,
                        lineHeight: "34px",
                        padding: "0 12px",
                        border: "1px solid var(--color-border-dark)",
                        color: "var(--color-text-secondary)",
                      }}
                    >
                      ••••••••••••••••
                    </code>
                    <Btn
                      id="btn-rotate-key"
                      variant="ghost"
                      size="sm"
                      data-agent-id="btn-rotate-key"
                      onClick={openChangeKey}
                    >
                      Change
                    </Btn>
                  </div>
                ) : (
                  <div className="max-w-[520px]">
                    <InlinePanel
                      title="Change API key"
                      onClose={closeChangeKey}
                      dirty={keyDraft.trim() !== ""}
                    >
                      <div className="flex items-end gap-2">
                        <div className="flex-1">
                          <Input
                            label="New key"
                            id="form-rotate-key"
                            type="password"
                            autoFocus
                            value={keyDraft}
                            onChange={(e) => setKeyDraft(e.target.value)}
                            placeholder="sk-ant-…"
                            error={keyError ?? undefined}
                          />
                        </div>
                        <div className="flex gap-2 pb-[2px]">
                          <Btn
                            variant="ghost"
                            size="sm"
                            onClick={closeChangeKey}
                            disabled={savingKey}
                          >
                            Cancel
                          </Btn>
                          <Btn
                            variant="primary"
                            size="sm"
                            onClick={saveKey}
                            disabled={savingKey || !keyDraft.trim()}
                          >
                            {savingKey ? "Saving…" : "Save"}
                          </Btn>
                        </div>
                      </div>
                      {!keyError && (
                        <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                          Stored encrypted. Never displayed again after saving.
                        </p>
                      )}
                    </InlinePanel>
                  </div>
                )}
              </div>

              <ProviderDetailsFields
                key={selected.id}
                provider={selected}
                kinds={kinds}
                onSaved={onProviderDetailsSaved}
                showTestHint={showTestHint}
              />

              <div
                className="mb-4 border-t pt-4"
                style={{ borderColor: "var(--color-border-dark)" }}
              >
                <p
                  className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Model Discovery URL
                </p>
                <div className="flex max-w-[520px] gap-2">
                  <input
                    className="min-w-0 flex-1 px-3 py-2 text-sm text-[var(--color-text-primary)] outline-none"
                    style={{
                      background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                      border: "1px solid var(--color-border-dark)",
                    }}
                    data-agent-id="model-discovery-url-input"
                    aria-label="Model Discovery URL"
                    value={discoveryUrlDraft}
                    onChange={(e) => setDiscoveryUrlDraft(e.target.value)}
                    placeholder={selected.discovery_url_default ?? ""}
                  />
                  <button
                    type="button"
                    onClick={saveDiscoveryUrl}
                    disabled={savingDiscoveryUrl}
                    className="flex shrink-0 items-center gap-1.5 border px-3 py-2 text-xs font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
                    style={{
                      border: "1px solid var(--color-border-dark)",
                      color: "var(--color-text-secondary)",
                    }}
                  >
                    {savingDiscoveryUrl ? (
                      <Loader2 size={12} className="animate-spin" />
                    ) : (
                      <Save size={12} />
                    )}
                    Save
                  </button>
                </div>
                <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                  {selected.discovery_url_default ? (
                    <>
                      Leave blank to use <code>{selected.discovery_url_default}</code>
                    </>
                  ) : (
                    "This kind has no default model list — set a URL to use Discover."
                  )}
                </p>
              </div>

              <div className="mb-3 flex items-center justify-between max-w-[900px]">
                <p
                  className="text-xs font-semibold uppercase tracking-wider"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Models
                </p>
                <div className="flex items-center gap-2">
                  <Btn
                    id="btn-refresh-all-models"
                    variant="ghost"
                    size="sm"
                    data-agent-id="btn-refresh-all-models"
                    icon={<RefreshCw size={12} />}
                    onClick={() => openRefresh(null)}
                    disabled={models.length === 0 || refreshBlockedReason !== undefined}
                    aria-describedby={refreshBlockedReason ? "refresh-blocked-reason" : undefined}
                  >
                    Refresh all models
                  </Btn>
                  {refreshBlockedReason && (
                    <span id="refresh-blocked-reason" className="sr-only">
                      {refreshBlockedReason}
                    </span>
                  )}
                  <Btn
                    id="btn-add-model"
                    variant="ghost"
                    size="sm"
                    data-agent-id="btn-add-model"
                    icon={<Plus size={12} />}
                    onClick={openAddModel}
                  >
                    Add model
                  </Btn>
                </div>
              </div>

              {refreshTarget && refreshTarget.modelIds === null && (
                <div className="mb-3 max-w-[900px]">
                  <ModelRefreshPanel
                    key={refreshTarget.key}
                    providerId={selected.id}
                    modelIds={null}
                    title="Refresh all models from provider"
                    applyDisabledReason={applyBlockedReason}
                    onClose={() => setRefreshTarget(null)}
                    onApplied={(result) =>
                      void reloadAfterRefresh(
                        selected.id,
                        result.models.some((o) => o.status === "refused")
                      )
                    }
                  />
                </div>
              )}

              {modelBandMode === "add" && (
                <div className="max-w-[900px]">
                  <InlineEditorBand
                    onCancel={cancelModelBand}
                    onSave={saveModelBand}
                    saving={savingModel}
                    saveDisabled={
                      !modelForm.model_identifier || !modelForm.display_name || retryDraftInvalid
                    }
                    dirty={modelFormDirty}
                    wide
                    initialFocusSelector={BAND_INITIAL_FOCUS}
                  >
                    <ModelEditorFields
                      providerId={selected.id}
                      providerKind={selected.kind}
                      mode="add"
                      form={modelForm}
                      onChange={changeModelForm}
                      retryErrors={retryErrors}
                      thinkingBudget={thinkingBudget}
                      tab={modelTab}
                      onTabChange={setModelTab}
                      errorTabs={errorTabs}
                      requiredErrors={requiredErrors}
                    />
                    {(modelError ?? hiddenBudgetError) && (
                      <p className="mt-2 text-xs" style={{ color: "var(--color-error)" }}>
                        {modelError ?? hiddenBudgetError}
                      </p>
                    )}
                  </InlineEditorBand>
                </div>
              )}

              <div className="max-w-[900px]">
                <DataTable
                  aria-label="Models"
                  columns={modelColumns}
                  rows={models}
                  getRowId={(m) => `model-${m.id}`}
                  page={1}
                  pageSize={Math.max(models.length, 1)}
                  totalCount={models.length}
                  onPageChange={() => {}}
                  hideFooter
                  emptyMessage="No models registered."
                  rowMenuLabel={(m) => `Actions for ${m.display_name}`}
                  rowMenu={modelRowMenu}
                  renderBelowRow={renderModelBelowRow}
                />
              </div>
            </div>
          )}
        </div>
      )}

      {removing && (
        <RemoveProviderModal
          provider={removing}
          onClose={() => setRemoving(null)}
          onRemoved={() => {
            setProviders((prev) => prev.filter((p) => p.id !== removing.id));
            if (selected?.id === removing.id) {
              setSelected(null);
              setModels([]);
            }
            setRemoving(null);
            invalidatePickerLists();
          }}
        />
      )}

      {removeModelTarget && selected && (
        <RemoveModelModal
          model={removeModelTarget}
          providerId={selected.id}
          onClose={() => setRemoveModelTarget(null)}
          onRemoved={(id) => {
            setModels((prev) => prev.filter((m) => m.id !== id));
            setRemoveModelTarget(null);
            invalidatePickerLists();
          }}
        />
      )}
    </div>
  );
}
