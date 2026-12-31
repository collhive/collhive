"use client";

import type { ModelListEntry, SystemConfigPatch, SystemConfigResponse } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { usePathname, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { ModelSetting } from "@/app/admin/_components/ModelSetting";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { TabStrip } from "@/app/admin/_components/TabStrip";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  completeEntries,
  entriesEqual,
  type ModelSettingErrorCode,
  modelSettingErrorOf,
  SETTING_RULE_TEXT,
} from "@/lib/modelList";

type SettingKey =
  | "supervisor"
  | "admin_agent"
  | "title_generator"
  | "guard"
  | "summary"
  | "prompt_improvement";
type Draft = Record<SettingKey, ModelListEntry[]>;

/** The URL query parameter holding the selected tab (`?tab=guard`) — the
 * same keys the Admin Assistant's `set_model_setting` /
 * `update_system_config` navigate with. */
export const TAB_QUERY_PARAM = "tab";

/** The six settings, one tab each, in page order — each one shared
 * `ModelSetting`. */
const SETTINGS: readonly {
  key: SettingKey;
  tab: string;
  id: string;
  label: string;
  description: string;
}[] = [
  {
    key: "supervisor",
    tab: "Supervisor",
    id: "form-supervisor-model",
    label: "Supervisor Model",
    description: "Picks which persona answers when a conversation has two or more selected.",
  },
  {
    key: "admin_agent",
    tab: "Studio Assistant",
    id: "form-admin-agent-model",
    label: "Studio Assistant Model",
    description: "Powers the Studio Assistant.",
  },
  {
    key: "title_generator",
    tab: "Conversation title",
    id: "form-title-generator-model",
    label: "Conversation Title Model",
    description:
      "Generates short titles for user conversations. Pick a cheap model — runs once per conversation.",
  },
  {
    key: "guard",
    tab: "Guard",
    id: "form-guard-model",
    label: "Guard Model (Chat Policy)",
    description:
      "Optional. Evaluates messages against the chat policy. Falls back to the turn's persona model when unset.",
  },
  {
    key: "summary",
    tab: "Conversation summary",
    id: "form-summary-model",
    label: "Conversation Summary Model",
    description:
      "Optional. Writes the rolling summary that stands in for older messages a model call cannot carry. Falls back to the answering persona's own models when unset. Pick a cheap model with a large context window.",
  },
  {
    key: "prompt_improvement",
    tab: "Prompt improvement",
    id: "form-prompt-improvement-model",
    label: "Prompt Improvement Model",
    description:
      'Powers "Improve my prompt" in the employee chat and the Studio Assistant: it rewrites the prompt a person is writing and says why. Leave it empty to switch the button off for everyone. Pick a cheap, fast model.',
  },
];

const TAB_ID_PREFIX = "models";

/** The tab a `?tab=` value names; anything else is the first. */
function tabOf(value: string | null): SettingKey {
  return SETTINGS.find((s) => s.key === value)?.key ?? SETTINGS[0].key;
}

/** The API's `<setting>_models` fields → one list per setting. */
function deriveDraft(c: SystemConfigResponse): Draft {
  return {
    supervisor: c.supervisor_models,
    admin_agent: c.admin_agent_models,
    title_generator: c.title_generator_models,
    guard: c.guard_models,
    summary: c.summary_models,
    prompt_improvement: c.prompt_improvement_models,
  };
}

/** …and back, for the CHANGED settings only: each
 * one's whole filled-in list. A setting the admin did not touch is not sent,
 * so it is never re-validated by a save of another. */
function toPatch(d: Draft, keys: readonly SettingKey[]): SystemConfigPatch {
  const patch: Record<string, unknown> = {};
  for (const key of keys) patch[`${key}_models`] = completeEntries(d[key]);
  return patch as SystemConfigPatch;
}

/** The setting a refusal names (`<setting>_models`), if it is one of ours. */
function settingOfRefusal(field: string | null | undefined): SettingKey | null {
  return SETTINGS.find((s) => `${s.key}_models` === field)?.key ?? null;
}

/**
 * Models (migrated onto the shared primitives): which models handle each
 * role, saved through the shared `StickySaveBar`.
 *
 * Six tabs — Supervisor, Studio Assistant, Conversation title, Guard, Conversation summary and Prompt improvement — each one shared `ModelSetting`: ONE ordered list of models and
 * chains, the first entry the first choice. **The selected tab is in the URL**
 * (`?tab=guard`), so a reload, a link or the Admin Assistant's navigate lands
 * on it; a missing or unknown value is the first tab. The drafts live on
 * the page, so switching tabs loses nothing; Save sends only the settings
 * that changed, from any tab (a tab with unsaved changes carries a dot). A
 * server refusal of a setting (a 422 `ModelSettingError`) is shown inline
 * under the setting it names (`setting`), worded by its `code` — and the
 * page switches to that tab; any other failure once, under the card.
 */
export function ModelsPageInner() {
  const client = useClient();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const selected = tabOf(searchParams.get(TAB_QUERY_PARAM));

  const [config, setConfig] = useState<SystemConfigResponse | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [settingError, setSettingError] = useState<{
    key: SettingKey;
    code: ModelSettingErrorCode;
  } | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  const load = useCallback(
    () =>
      client.admin
        .getSystemConfig()
        .then((c) => {
          setConfig(c);
          setDraft(deriveDraft(c));
          setSettingError(null);
        })
        .catch((e) => setSaveError(apiErrorText(e, "Failed to load the model settings"))),
    [client]
  );

  useEffect(() => {
    load().finally(() => setLoading(false));
  }, [load]);

  // The Admin Assistant's model-setting tools (`set_model_setting`, and
  // `update_system_config` touching a model field) navigate here on success
  // to `?tab=<the setting changed>`: the URL selects the tab, and a same-page navigate reloads the
  // settings. The shared model and chain lists every picker reads refresh on
  // the same event by themselves (`lib/sharedResource.ts` invalidates every
  // resource on an `AGENT_NAVIGATE_EVENT`).
  useAgentNavigateReload(load);

  // The tab is written with the browser's own `history.replaceState`, which
  // the App Router integrates (`useSearchParams` follows it) — NOT
  // `router.replace`: in a production build, a page opened by a hard load of
  // a URL that already carries a query (a reload on `?tab=guard`, a shared
  // link) ignores every later search-only `router.replace/push` (the URL and
  // `useSearchParams` stay on the loaded tab), so the tabs would stop working
  // after a reload. `replaceState` has no such state, and needs no server
  // round trip for a view of the same page. The state argument is `null`: a
  // call that passes Next's own history state back is taken for Next's
  // internal bookkeeping and not synced into `useSearchParams`.
  const selectTab = useCallback(
    (key: string) => {
      window.history.replaceState(null, "", `${pathname}?${TAB_QUERY_PARAM}=${key}`);
    },
    [pathname]
  );

  // The Admin Assistant navigates here with `?tab=<setting>` (it uses
  // `router.push`, which the quirk above can ignore): follow the tab its route
  // names ourselves.
  useEffect(() => {
    function onAgentNavigate(e: Event) {
      const route = (e as CustomEvent<AgentNavigateDetail>).detail?.route;
      if (!route) return;
      const url = new URL(route, window.location.origin);
      const tab = url.searchParams.get(TAB_QUERY_PARAM);
      if (url.pathname === pathname && tab && SETTINGS.some((s) => s.key === tab)) selectTab(tab);
    }
    window.addEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
    return () => window.removeEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
  }, [pathname, selectTab]);

  const saved = config ? deriveDraft(config) : null;
  const changed = SETTINGS.filter(
    (s) => draft && saved && !entriesEqual(draft[s.key], saved[s.key])
  ).map((s) => s.key);
  const dirty = changed.length > 0;

  function update(key: SettingKey, value: ModelListEntry[]) {
    setDraft((d) => (d ? { ...d, [key]: value } : d));
    setSettingError((e) => (e?.key === key ? null : e));
    setSaveError(null);
  }

  async function save() {
    if (!draft) return;
    setSaving(true);
    setSettingError(null);
    setSaveError(null);
    try {
      const updated = await client.admin.patchSystemConfig(toPatch(draft, changed));
      setConfig(updated);
      setDraft(deriveDraft(updated));
    } catch (e) {
      const refusal = modelSettingErrorOf(e);
      const key = settingOfRefusal(refusal?.setting);
      if (refusal && key) {
        setSettingError({ key, code: refusal.code });
        // Show the refusal where it belongs.
        if (key !== selected) selectTab(key);
        return;
      }
      if (refusal) {
        setSaveError(SETTING_RULE_TEXT[refusal.code]);
        return;
      }
      setSaveError(apiErrorText(e, "Failed to save the model settings"));
    } finally {
      setSaving(false);
    }
  }

  function cancel() {
    if (config) setDraft(deriveDraft(config));
    setSettingError(null);
    setSaveError(null);
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  const current = SETTINGS.find((s) => s.key === selected) ?? SETTINGS[0];

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <PageHeader title="Models" description="Configure which LLM models handle each role." />

        <div className="max-w-2xl space-y-8">
          <div className="space-y-4">
            <TabStrip
              aria-label="Model roles"
              idPrefix={TAB_ID_PREFIX}
              selected={selected}
              onSelect={selectTab}
              tabs={SETTINGS.map((s) => ({
                key: s.key,
                label: s.tab,
                marked: changed.includes(s.key),
              }))}
            />
            <div
              role="tabpanel"
              id={`${TAB_ID_PREFIX}-panel-${current.key}`}
              aria-labelledby={`${TAB_ID_PREFIX}-tab-${current.key}`}
              className="border p-6"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                borderColor: "var(--color-border-dark)",
              }}
            >
              {draft && (
                <ModelSetting
                  key={current.key}
                  id={current.id}
                  label={current.label}
                  description={current.description}
                  value={draft[current.key]}
                  onChange={(v) => update(current.key, v)}
                  emptyMessage={
                    current.key === "guard"
                      ? "No guard model — the turn's persona model is used."
                      : current.key === "summary"
                        ? "No summary model — the answering persona's own models write it."
                        : current.key === "prompt_improvement"
                          ? "No model — Improve my prompt is off for everyone."
                          : "No models — this role is not set."
                  }
                  error={settingError?.key === current.key ? settingError.code : null}
                  disabled={saving}
                />
              )}
            </div>
          </div>

          {saveError && (
            <p className="text-xs" role="alert" style={{ color: "var(--color-error)" }}>
              {saveError}
            </p>
          )}

          {config && (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Last updated: {new Date(config.updated_at).toLocaleString()}
            </p>
          )}
        </div>
      </div>

      <StickySaveBar dirty={dirty} onCancel={cancel} onSave={save} saving={saving} />
    </div>
  );
}
