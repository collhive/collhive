"use client";

import type {
  SystemConfigPatch,
  SystemConfigResponse,
  TenantAuthSources,
  TenantConfigAdminResponse,
  TenantConfigPatch,
} from "@collhive/types";
import { Database, Download, Layers, Loader2, Server, Settings } from "lucide-react";
import { usePathname, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { apiErrorText } from "@/lib/apiErrorText";
import { chatPersonasLimitError } from "@/lib/chatPersonasLimit";
import { chatTurnLimitError } from "@/lib/chatTurnLimit";
import { useClient } from "@/lib/client";
import { historyLimitError } from "@/lib/historyLimit";
import { sandboxCeilingError } from "@/lib/sandboxCeiling";
import { summaryLimitError } from "@/lib/summaryLimit";
import { type TabId, tabFromParam } from "@/lib/systemTabs";
import { ChatDataTab } from "./_components/ChatDataTab";
import { DefinitionSourcesTab } from "./_components/DefinitionSourcesTab";
import { IdentitySsoTab } from "./_components/IdentitySsoTab";
import { PlatformTab } from "./_components/PlatformTab";
import { SandboxRunnersTab } from "./_components/SandboxRunnersTab";

function deriveSystemDraft(sys: SystemConfigResponse): SystemConfigPatch {
  return {
    update_channel: sys.update_channel,
    offline_mode: sys.offline_mode,
    maintenance_mode: sys.maintenance_mode,
    maintenance_message: sys.maintenance_message ?? "",
    tool_error_policy: sys.tool_error_policy,
    ask_before_tool: sys.ask_before_tool,
    automations_allow_writes: sys.automations_allow_writes,
    push_notifications_enabled: sys.push_notifications_enabled,
    environment_max_sandboxes_total: sys.environment_max_sandboxes_total,
    chat_user_running_turns_limit: sys.chat_user_running_turns_limit,
    chat_max_personas_per_turn: sys.chat_max_personas_per_turn,
    history_max_tokens: sys.history_max_tokens,
    summarise_older_messages: sys.summarise_older_messages,
    summary_max_tokens: sys.summary_max_tokens,
  };
}

function deriveTenantDraft(tenant: TenantConfigAdminResponse): TenantConfigPatch {
  return {
    public_url: tenant.public_url ?? "",
    frontend_url: tenant.frontend_url ?? "",
    oidc_issuer: tenant.oidc_issuer ?? "",
    oidc_client_id: tenant.oidc_client_id ?? "",
    oidc_scopes: tenant.oidc_scopes ?? "",
    oidc_audience: tenant.oidc_audience ?? "",
    detailed_view_mode: tenant.detailed_view_mode,
    conversation_retention_days: tenant.conversation_retention_days ?? null,
  };
}

// All draft fields are scalars (string/boolean/number/null), so a shallow
// per-key comparison is a full equality check. `?? ""` normalises
// null/undefined vs "" before comparing — an optional string field's
// onChange writes `null` on empty while `deriveTenantDraft` maps the
// server's null to "", so a no-op edit (type a character, delete it) must
// not read as dirty forever.
function shallowEqual<T extends Record<string, unknown>>(a: T, b: T): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    const av = a[k as keyof T] ?? "";
    const bv = b[k as keyof T] ?? "";
    if (av !== bv) return false;
  }
  return true;
}

// Lifts just `keys` out of `obj` into a new object. Used both by the two
// partial `systemDraft` savers (Platform tab / Chat & Data tab) to advance
// the baseline and draft mirror for ONLY the fields that saver actually
// PATCHed, AND by the per-tab `dirty`/cancel computations below to compare/reset only the slice of the shared draft the ACTIVE tab
// owns — `systemDraft`/`tenantDraft` are each shared by two tabs, so a
// whole-object dirty check would report a tab dirty because of the OTHER
// tab's unsaved edit.
function pick<T extends Record<string, unknown>, K extends keyof T>(
  obj: T,
  keys: readonly K[]
): Pick<T, K> {
  const result = {} as Pick<T, K>;
  for (const k of keys) {
    result[k] = obj[k];
  }
  return result;
}

// The Platform tab owns these system_config fields; Chat & Data owns
// `tool_error_policy` (see the comments on the two savers below).
const PLATFORM_SYSTEM_KEYS = [
  "update_channel",
  "offline_mode",
  "maintenance_mode",
  "maintenance_message",
  "environment_max_sandboxes_total",
] as const satisfies readonly (keyof SystemConfigPatch)[];
const CHAT_DATA_SYSTEM_KEYS = [
  "tool_error_policy",
  "ask_before_tool",
  "automations_allow_writes",
  "push_notifications_enabled",
  "chat_user_running_turns_limit",
  "chat_max_personas_per_turn",
  "history_max_tokens",
  "summarise_older_messages",
  "summary_max_tokens",
] as const satisfies readonly (keyof SystemConfigPatch)[];

// The Identity & SSO tab owns these tenant_config fields; Chat & Data owns
// detailed_view_mode/conversation_retention_days. auth_sources is its own
// dedicated guard-railed flow (AuthSourcesChange, inside IdentitySsoTab),
// never part of this shared draft.
const IDENTITY_TENANT_KEYS = [
  "public_url",
  "frontend_url",
  "oidc_issuer",
  "oidc_client_id",
  "oidc_scopes",
  "oidc_audience",
] as const satisfies readonly (keyof TenantConfigPatch)[];
const CHAT_DATA_TENANT_KEYS = [
  "detailed_view_mode",
  "conversation_retention_days",
] as const satisfies readonly (keyof TenantConfigPatch)[];

/**
 * System (migrated onto the shared primitives). Each tab's own
 * hand-rolled "Save Changes" header button is replaced by ONE shared
 * `StickySaveBar` at the page's bottom, whose `dirty`/`onSave`/`onCancel`
 * follow whichever tab is currently active — "ordinary form fields ...
 * stay always-editable with the sticky save bar" per the admin portal's
 * pattern rule. `AuthSourcesModal` (a guarded setting — a server guard
 * rail AND a session-ending consequence) is the one exception, per that
 * SAME rule: it renders read-only behind a "Change" control that expands
 * an inline editor in place (`IdentitySsoTab`'s own `AuthSourcesChange`),
 * independent of this page-level save bar.
 */
export function SystemPageInner() {
  const client = useClient();
  const pathname = usePathname();
  const searchParams = useSearchParams();

  // System config (Platform tab)
  const [systemConfig, setSystemConfig] = useState<SystemConfigResponse | null>(null);
  const [systemDraft, setSystemDraft] = useState<SystemConfigPatch>({});
  const [systemSaving, setSystemSaving] = useState(false);
  const [systemSaveError, setSystemSaveError] = useState<string | null>(null);

  // Tenant config (Identity & SSO + Chat & Data tabs)
  const [tenantConfig, setTenantConfig] = useState<TenantConfigAdminResponse | null>(null);
  const [tenantDraft, setTenantDraft] = useState<TenantConfigPatch>({});
  const [tenantSaving, setTenantSaving] = useState(false);
  const [tenantSaveError, setTenantSaveError] = useState<string | null>(null);

  // auth_sources — its own state, not part of `tenantDraft`
  // above: it changes through its own dedicated guarded-inline flow
  // (AuthSourcesChange, PATCH /api/admin/tenant/auth-sources), not this
  // page's shared save bar, so it has no dirty/pristine draft to track.
  const [authSources, setAuthSources] = useState<TenantAuthSources | null>(null);

  const [loading, setLoading] = useState(true);
  // The tab lives in the address (`?tab=`), so a reload or a link keeps it; an unknown value
  // opens the first tab. `&runner=<id>` opens that runner's panel on the Sandbox runners tab.
  const [tab, setTab] = useState<TabId>(() => tabFromParam(searchParams.get("tab")) ?? "platform");
  const [deepLinkedRunner, setDeepLinkedRunner] = useState<string | null>(() =>
    tabFromParam(searchParams.get("tab")) === "sandbox-runners" ? searchParams.get("runner") : null
  );
  const tabParam = tabFromParam(searchParams.get("tab"));
  // Follow the address both ways: the Studio Assistant's navigation names a tab, and the sidebar's
  // plain System link (no `?tab=`) shows the first tab again.
  useEffect(() => {
    setTab(tabParam ?? "platform");
  }, [tabParam]);
  // Written with the browser's own `history.replaceState`, which the App Router follows
  // (`useSearchParams`) and which adds no history entry: after a hard load of an address that
  // already carries a query, a search-only `router.replace` is ignored (the same as Models).
  function selectTab(id: TabId) {
    setTab(id);
    setDeepLinkedRunner(null);
    window.history.replaceState(null, "", `${pathname}?tab=${id}`);
  }

  // Mirrors of each current draft and its last-loaded-from-server value,
  // kept outside React state so `load()` can decide synchronously whether a
  // given draft is pristine. A same-route reload
  // (e.g. from the assistant's read-only `navigate` tool, or its
  // update_system_config tool) must not clobber an admin's in-progress,
  // unsaved edits on EITHER draft — but should refresh a draft that hasn't
  // been touched since its last load. The two drafts are independent: an
  // `update_system_config` navigate must not reset a dirty tenant draft
  // (Identity & SSO tab) just because only system_config changed, and vice
  // versa.
  const systemDraftRef = useRef<SystemConfigPatch>({});
  useEffect(() => {
    systemDraftRef.current = systemDraft;
  }, [systemDraft]);
  const lastLoadedSystemRef = useRef<SystemConfigPatch | null>(null);

  const tenantDraftRef = useRef<TenantConfigPatch>({});
  useEffect(() => {
    tenantDraftRef.current = tenantDraft;
  }, [tenantDraft]);
  const lastLoadedTenantRef = useRef<TenantConfigPatch | null>(null);

  const load = useCallback(async () => {
    const [sys, tenant] = await Promise.all([
      client.admin.getSystemConfig(),
      client.admin.getTenantConfig(),
    ]);
    setSystemConfig(sys);

    const freshSystem = deriveSystemDraft(sys);
    const systemPristine =
      lastLoadedSystemRef.current === null ||
      shallowEqual(systemDraftRef.current, lastLoadedSystemRef.current);
    lastLoadedSystemRef.current = freshSystem;
    if (systemPristine) {
      setSystemDraft(freshSystem);
      systemDraftRef.current = freshSystem;
    }

    setTenantConfig(tenant);
    const freshTenant = deriveTenantDraft(tenant);
    const tenantPristine =
      lastLoadedTenantRef.current === null ||
      shallowEqual(tenantDraftRef.current, lastLoadedTenantRef.current);
    lastLoadedTenantRef.current = freshTenant;
    if (tenantPristine) {
      setTenantDraft(freshTenant);
      tenantDraftRef.current = freshTenant;
    }
    setAuthSources(tenant.auth_sources);
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  // The assistant's update_system_config / update_tenant_config tools
  // navigate here on success; when we are ALREADY on this route that
  // navigation is a no-op, so reload on the broadcast instead (see
  // hooks/useAgentNavigateReload.ts). This also re-syncs the draft form
  // state with the assistant's change — but only for whichever draft is
  // still pristine; a dirty draft is left alone (see `load` above).
  useAgentNavigateReload(load);

  // The Platform tab patches only the ops fields it owns. tool_error_policy also
  // lives on system_config but is edited on the Chat & Data tab — omitting it here
  // (the PATCH handler is exclude_unset) keeps an unsaved edit on the other tab from
  // being persisted by a Platform save.
  async function saveSystemConfig() {
    // The sandbox ceiling's inline error says what to fix; nothing is sent
    // until it is (the server would refuse it anyway).
    if (sandboxCeilingError(systemDraft.environment_max_sandboxes_total)) return;
    setSystemSaving(true);
    setSystemSaveError(null);
    try {
      const updated = await client.admin.patchSystemConfig({
        update_channel: systemDraft.update_channel,
        offline_mode: systemDraft.offline_mode,
        maintenance_mode: systemDraft.maintenance_mode,
        maintenance_message: systemDraft.maintenance_message || null,
        environment_max_sandboxes_total: systemDraft.environment_max_sandboxes_total,
      });
      setSystemConfig(updated);
      // Advance the baseline (and the draft mirror) for ONLY the keys this
      // save actually PATCHed, so a later same-route reload can tell this
      // draft is pristine again — otherwise it reads as dirty forever and
      // no subsequent assistant edit is ever reflected. Merging in just `saved` (not replacing wholesale with
      // `deriveSystemDraft(updated)`) leaves an unsaved edit to
      // `tool_error_policy` on the Chat & Data tab untouched instead of
      // reverting it to the server's current value.
      const saved = pick(deriveSystemDraft(updated), PLATFORM_SYSTEM_KEYS);
      lastLoadedSystemRef.current = { ...lastLoadedSystemRef.current, ...saved };
      const nextDraft = { ...systemDraftRef.current, ...saved };
      systemDraftRef.current = nextDraft;
      setSystemDraft(nextDraft);
    } catch (e) {
      setSystemSaveError(apiErrorText(e, "Save failed"));
    } finally {
      setSystemSaving(false);
    }
  }

  async function saveTenantConfig() {
    setTenantSaving(true);
    setTenantSaveError(null);
    try {
      const patch: TenantConfigPatch = {
        ...pick(tenantDraft, IDENTITY_TENANT_KEYS),
        frontend_url: tenantDraft.frontend_url?.trim() || null,
        oidc_issuer: tenantDraft.oidc_issuer?.trim() || null,
        oidc_client_id: tenantDraft.oidc_client_id?.trim() || null,
        oidc_scopes: tenantDraft.oidc_scopes?.trim() || null,
        oidc_audience: tenantDraft.oidc_audience?.trim() || null,
      };
      const updatedTenant = await client.admin.patchTenantConfig(patch);
      setTenantConfig(updatedTenant);
      // Advance the baseline (and the draft mirror) for ONLY the keys this
      // save actually PATCHed (this tab's own — Chat & Data's
      // detailed_view_mode/conversation_retention_days are untouched),
      // mirroring the system-draft savers.
      const saved = pick(deriveTenantDraft(updatedTenant), IDENTITY_TENANT_KEYS);
      lastLoadedTenantRef.current = { ...lastLoadedTenantRef.current, ...saved };
      const nextDraft = { ...tenantDraftRef.current, ...saved };
      tenantDraftRef.current = nextDraft;
      setTenantDraft(nextDraft);
    } catch (e) {
      setTenantSaveError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setTenantSaving(false);
    }
  }

  // Chat & Data tab writes to BOTH tenant_config (detailed view / retention) and
  // system_config (tool_error_policy, automations_allow_writes, push_notifications_enabled, chat_user_running_turns_limit, chat_max_personas_per_turn, history_max_tokens, summarise_older_messages, summary_max_tokens) — the tab is organized by BEHAVIOUR, the
  // fields it edits live on two different backend tables.
  async function saveChatDataTab() {
    // The turn limit's inline error says what to fix; nothing is sent until it
    // is (the server would refuse it anyway).
    if (chatTurnLimitError(systemDraft.chat_user_running_turns_limit)) return;
    if (chatPersonasLimitError(systemDraft.chat_max_personas_per_turn)) return;
    if (historyLimitError(systemDraft.history_max_tokens)) return;
    if (summaryLimitError(systemDraft.summary_max_tokens)) return;
    setTenantSaving(true);
    setTenantSaveError(null);
    try {
      const tenantPatch: TenantConfigPatch = {
        ...pick(tenantDraft, CHAT_DATA_TENANT_KEYS),
      };
      const [updatedTenant, updatedSystem] = await Promise.all([
        client.admin.patchTenantConfig(tenantPatch),
        client.admin.patchSystemConfig({
          tool_error_policy: systemDraft.tool_error_policy,
          ask_before_tool: systemDraft.ask_before_tool,
          automations_allow_writes: systemDraft.automations_allow_writes,
          push_notifications_enabled: systemDraft.push_notifications_enabled,
          chat_user_running_turns_limit: systemDraft.chat_user_running_turns_limit,
          chat_max_personas_per_turn: systemDraft.chat_max_personas_per_turn,
          history_max_tokens: systemDraft.history_max_tokens,
          summarise_older_messages: systemDraft.summarise_older_messages,
          summary_max_tokens: systemDraft.summary_max_tokens,
        }),
      ]);
      setSystemConfig(updatedSystem);
      setTenantConfig(updatedTenant);
      // Advance both baselines (and draft mirrors) for ONLY the keys each
      // save actually PATCHed, so a later same-route reload can tell each
      // draft is pristine again — otherwise they read as dirty forever and
      // no subsequent assistant edit is ever reflected. Both are shared with the OTHER tab (Platform owns the
      // rest of system_config; Identity & SSO owns the rest of
      // tenant_config), so only this tab's own keys are merged in — a
      // still-unsaved edit on the other tab is left alone rather than
      // reverted to the server's current value.
      const savedSystem = pick(deriveSystemDraft(updatedSystem), CHAT_DATA_SYSTEM_KEYS);
      lastLoadedSystemRef.current = { ...lastLoadedSystemRef.current, ...savedSystem };
      const nextSystemDraft = { ...systemDraftRef.current, ...savedSystem };
      systemDraftRef.current = nextSystemDraft;
      setSystemDraft(nextSystemDraft);

      const savedTenant = pick(deriveTenantDraft(updatedTenant), CHAT_DATA_TENANT_KEYS);
      lastLoadedTenantRef.current = { ...lastLoadedTenantRef.current, ...savedTenant };
      const nextTenantDraft = { ...tenantDraftRef.current, ...savedTenant };
      tenantDraftRef.current = nextTenantDraft;
      setTenantDraft(nextTenantDraft);
    } catch (e) {
      setTenantSaveError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setTenantSaving(false);
    }
  }

  // Per-tab dirty — each shared draft is compared only on
  // the slice of fields the ACTIVE tab owns, mirroring the savers' own
  // partial-PATCH boundaries above; otherwise an edit on one tab would show
  // as "unsaved changes" while the ADMIN is looking at a different,
  // untouched tab.
  const platformDirty =
    systemConfig != null &&
    !shallowEqual(
      pick(systemDraft, PLATFORM_SYSTEM_KEYS),
      pick(deriveSystemDraft(systemConfig), PLATFORM_SYSTEM_KEYS)
    );
  const identityDirty =
    tenantConfig != null &&
    !shallowEqual(
      pick(tenantDraft, IDENTITY_TENANT_KEYS),
      pick(deriveTenantDraft(tenantConfig), IDENTITY_TENANT_KEYS)
    );
  const chatDataDirty =
    (systemConfig != null &&
      !shallowEqual(
        pick(systemDraft, CHAT_DATA_SYSTEM_KEYS),
        pick(deriveSystemDraft(systemConfig), CHAT_DATA_SYSTEM_KEYS)
      )) ||
    (tenantConfig != null &&
      !shallowEqual(
        pick(tenantDraft, CHAT_DATA_TENANT_KEYS),
        pick(deriveTenantDraft(tenantConfig), CHAT_DATA_TENANT_KEYS)
      ));

  // The Definition sources tab saves on its own (inline panels): nothing for the sticky bar.
  const activeDirty =
    tab === "platform"
      ? platformDirty
      : tab === "identity-sso"
        ? identityDirty
        : tab === "chat-data"
          ? chatDataDirty
          : false;
  const activeSaving = tab === "platform" ? systemSaving : tenantSaving;

  function activeSave() {
    if (tab === "platform") void saveSystemConfig();
    else if (tab === "identity-sso") void saveTenantConfig();
    else if (tab === "chat-data") void saveChatDataTab();
  }

  function activeCancel() {
    if (tab === "platform") {
      if (!systemConfig) return;
      const fresh = pick(deriveSystemDraft(systemConfig), PLATFORM_SYSTEM_KEYS);
      setSystemDraft((d) => ({ ...d, ...fresh }));
      setSystemSaveError(null);
    } else if (tab === "identity-sso") {
      if (!tenantConfig) return;
      const fresh = pick(deriveTenantDraft(tenantConfig), IDENTITY_TENANT_KEYS);
      setTenantDraft((d) => ({ ...d, ...fresh }));
    } else if (tab === "chat-data") {
      if (systemConfig) {
        const freshSystem = pick(deriveSystemDraft(systemConfig), CHAT_DATA_SYSTEM_KEYS);
        setSystemDraft((d) => ({ ...d, ...freshSystem }));
      }
      if (tenantConfig) {
        const freshTenant = pick(deriveTenantDraft(tenantConfig), CHAT_DATA_TENANT_KEYS);
        setTenantDraft((d) => ({ ...d, ...freshTenant }));
      }
    }
    setTenantSaveError(null);
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <PageHeader title="System" description="Platform-level configuration." />

        <div
          data-scroll-x
          className="mb-6 flex max-w-full gap-1 overflow-x-auto rounded-none border p-1 sm:flex-wrap sm:overflow-visible"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
            borderColor: "var(--color-border-dark)",
            width: "fit-content",
          }}
        >
          {(
            [
              ["platform", "Platform", Settings],
              ["identity-sso", "Identity & SSO", Layers],
              ["chat-data", "Chat & Data", Database],
              ["definition-sources", "Definition sources", Download],
              ["sandbox-runners", "Sandbox runners", Server],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              type="button"
              key={id}
              onClick={() => selectTab(id)}
              className="flex shrink-0 items-center gap-2 whitespace-nowrap rounded-none px-4 py-2 text-sm font-medium transition-colors"
              style={{
                background:
                  tab === id
                    ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
                    : "transparent",
                color: tab === id ? "var(--color-accent-text)" : "var(--color-text-secondary)",
              }}
            >
              <Icon size={14} />
              {label}
            </button>
          ))}
        </div>

        {tab === "platform" && (
          <PlatformTab
            config={systemConfig}
            draft={systemDraft}
            saveError={systemSaveError}
            onDraftChange={(patch) => setSystemDraft((d) => ({ ...d, ...patch }))}
          />
        )}
        {tab === "identity-sso" && (
          <IdentitySsoTab
            draft={tenantDraft}
            saveError={tenantSaveError}
            onDraftChange={(patch) => setTenantDraft((d) => ({ ...d, ...patch }))}
            authSources={authSources}
            onAuthSourcesChanged={(updated) => {
              setAuthSources(updated.auth_sources);
              setTenantConfig(updated);
            }}
          />
        )}
        {tab === "definition-sources" && <DefinitionSourcesTab />}
        {tab === "sandbox-runners" && <SandboxRunnersTab openRunnerId={deepLinkedRunner} />}
        {tab === "chat-data" && (
          <ChatDataTab
            draft={tenantDraft}
            systemDraft={systemDraft}
            saveError={tenantSaveError}
            onDraftChange={(patch) => setTenantDraft((d) => ({ ...d, ...patch }))}
            onSystemDraftChange={(patch) => setSystemDraft((d) => ({ ...d, ...patch }))}
          />
        )}
      </div>

      <StickySaveBar
        dirty={activeDirty}
        onCancel={activeCancel}
        onSave={activeSave}
        saving={activeSaving}
      />
    </div>
  );
}
