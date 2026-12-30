"use client";

import type {
  LocalMcpServerResponse,
  McpAuthType,
  McpServerResponse,
  McpTestResult,
  RemovedToolInUse,
  WrapperResponse,
} from "@collhive/types";
import { Loader2, Plus } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { FilterRow } from "@/app/admin/_components/FilterRow";
import { formatManifestDate, toolCountLabel } from "@/app/admin/_components/formatManifestDate";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { McpServerToolsPanel } from "@/app/admin/_components/McpServerToolsPanel";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import type { RowMenuItem } from "@/app/admin/_components/RowMenu";
import { rowMenuTriggerId } from "@/app/admin/_components/RowMenu";
import { SegmentedControl } from "@/app/admin/_components/SegmentedControl";
import { ManualWrapperForm } from "@/app/admin/tools/api-wrappers/_components/ManualWrapperForm";
import { RefreshSpecDiffPanel } from "@/app/admin/tools/api-wrappers/_components/RefreshSpecDiffPanel";
import { WrapperOperationTestPanel } from "@/app/admin/tools/api-wrappers/_components/WrapperOperationTestPanel";
import { RemoveLocalServerModal } from "@/app/admin/tools/local-mcp-servers/_components/RemoveLocalServerModal";
import { AuthConfigSection } from "@/components/auth-config/AuthConfigSection";
import { useAdminFeatures } from "@/hooks/useAdminFeatures";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { oauthConnectSkipOf } from "@/lib/oauthConnect";
import { DisableToolModal } from "../_components/DisableToolModal";
import { RowToggleRefusal } from "../_components/RowToggleRefusal";
import { useRowEnabledToggle } from "../_components/useRowEnabledToggle";
import { DeleteMcpServerModal } from "./_components/DeleteMcpServerModal";
import { KIND_LABEL } from "./_components/McpServerKindBadge";
import { NativeEditPanel } from "./_components/NativeEditPanel";
import { OwnAdminCredentialInline } from "./_components/OwnAdminCredentialInline";
import { OwnAdminOAuthConnect } from "./_components/OwnAdminOAuthConnect";
import { RemovedToolsInUseWarning } from "./_components/RemovedToolsInUseWarning";
import { TestResultBadge } from "./_components/TestResultBadge";

/** Kinds managed on their own tabs (Environments, Built-in): never listed here. */
const HIDDEN_KINDS: ReadonlySet<string> = new Set(["environment", "builtin", "service"]);

const KIND_FILTER_OPTIONS = [
  { value: "all" as const, label: "All" },
  { value: "native_mcp" as const, label: "Native MCP" },
  { value: "local" as const, label: "Local" },
  { value: "wrapper" as const, label: "API Wrapper" },
];

/**
 * Human labels for the Auth column — this column used to
 * print the raw stored value. `mcp_servers.auth_type` is the closed set
 * `McpAuthType` (`none`/`static_api_key`/`oauth`, DB CHECK)
 * or NULL; both NULL and `none` render as "—". Any other string
 * falls back to the raw value rather than being hidden, so a value the
 * map does not know about stays visible instead of reading as "no auth".
 */
const AUTH_TYPE_LABEL: Record<McpAuthType, string> = {
  none: "—",
  oauth: "OAuth 2.0",
  static_api_key: "API Key",
};

function isMcpAuthType(value: string): value is McpAuthType {
  return Object.hasOwn(AUTH_TYPE_LABEL, value);
}

function authTypeLabel(authType: string | null): string {
  if (!authType) return "—";
  return isMcpAuthType(authType) ? AUTH_TYPE_LABEL[authType] : authType;
}

type PanelKind =
  | "edit"
  | "test-connection"
  | "edit-wrapper"
  | "test-operation"
  | "refresh-spec"
  | "view-tools";
interface ActivePanel {
  serverId: string;
  kind: PanelKind;
}

function matchesSearch(s: McpServerResponse, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (s.display_name.toLowerCase().includes(q)) return true;
  return (s.base_url ?? "").toLowerCase().includes(q);
}

/**
 * The admin MCP Servers page (migrated onto the shared
 * primitives and off every form dialog): `PageHeader`/
 * `FilterRow`/`DataTable`/`RowMenu`, replacing the old `HideableListPanel`
 * master/detail layout (`McpServersGroupedList` + the three kind-specific
 * detail panes).
 *
 * **Dialog → replacement table** (see UX.md for the full writeup):
 *   - `AddServerModal` + `AddServerKindPicker` → route page `/admin/
 *     mcp-servers/new`.
 *   - `EditServerModal` (native) → `NativeEditPanel`, an inline editor
 *     under the row for Name/Base URL only; the separate "Authentication"
 *     (`AuthConfigSection`) renders alongside it, and is
 *     the one place auth is edited.
 *   - `SwitchAuthTypeModal` — kept as-is (unchanged `ConfirmModal`,
 *     reached from inside `AuthConfigSection`); destructive (deletes
 *     employee OAuth connections), exact warning text untouched.
 *   - `OperationTestModal`/`RefreshSpecDiffModal` → `InlinePanel`s under
 *     an api-wrapper row's kebab ("Test operation"/"Refresh spec").
 *   - `EditLocalServerModal` → route page `/admin/tools/mcp-servers/local/
 *     [id]/edit`.
 *   - Native/unknown-kind delete (previously an UNCONFIRMED direct call)
 *     → `DeleteMcpServerModal`, a `ConfirmModal`. Local delete stays
 *     `RemoveLocalServerModal` (already confirmed); wrapper rows carry no
 *     delete action.
 *
 * "View tools", on every kind's row menu, opens
 * `McpServerToolsPanel` — what the server publishes, which shared skills
 * use each tool, and the raw manifest.
 *
 * Only ONE row's panel is open at a time (`activePanel`), same
 * single-expanded-row convention as `UsersPageInner`/`PersonasPageInner`.
 *
 * **Deviation from the design** (documented in UX.md): "Refresh spec" is
 * offered on every wrapper row's kebab regardless of whether it has a
 * `spec_url` configured (checking that would mean pre-fetching every
 * wrapper just to build the row menu) — the panel itself says so and
 * offers nothing further when there's no spec URL, rather than hiding the
 * menu item conditionally.
 *
 * Deep link: `?server=<id>` scrolls the row into view; for a wrapper row
 * it also auto-opens "Edit wrapper" (the operations list's new home,
 * reached from the skill editor's "View in API Wrapper ↗"); for a native
 * row it opens the Edit panel, so a server just registered from "Add
 * server" lands on its Authentication section; a local row
 * only gets its row menu trigger focused.
 */
export function McpServersPageInner() {
  const client = useClient();
  const router = useRouter();
  const searchParams = useSearchParams();

  const [servers, setServers] = useState<McpServerResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [kindFilter, setKindFilter] = useState<"all" | "native_mcp" | "local" | "wrapper">("all");
  // The Local filter shows while local servers are offered, or while any
  // exist (they stay editable while the desktop app is parked).
  const localOffered = useAdminFeatures()?.local_mcp_servers === true;
  const kindFilterOptions =
    localOffered || servers.some((s) => s.kind === "local")
      ? KIND_FILTER_OPTIONS
      : KIND_FILTER_OPTIONS.filter((o) => o.value !== "local");
  const [activePanel, setActivePanel] = useState<ActivePanel | null>(null);
  // Reset whenever a NEW panel
  // opens (setActivePanel below always clears this first); NativeEditPanel
  // and ManualWrapperForm report their own live dirty state up via
  // onDirtyChange, so InlinePanel's own dirty={} can gate Escape.
  const [editDirty, setEditDirty] = useState(false);
  // Resets on EVERY activePanel transition (open/close/switch-kind) — a
  // fresh object identity from any setActivePanel(...) call site is
  // enough to fire this, so no individual call site needs its own reset.
  // biome-ignore lint/correctness/useExhaustiveDependencies: deliberate reset-on-panel-change, activePanel's VALUE isn't read inside — only its identity changing matters
  useEffect(() => {
    setEditDirty(false);
  }, [activePanel]);
  const [deleting, setDeleting] = useState<McpServerResponse | null>(null);
  const [removingLocal, setRemovingLocal] = useState<LocalMcpServerResponse | null>(null);
  const [removingLocalError, setRemovingLocalError] = useState<string | null>(null);

  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, McpTestResult>>({});
  const [refreshingId, setRefreshingId] = useState<string | null>(null);
  const [justRefreshedIds, setJustRefreshedIds] = useState<Set<string>>(new Set());
  // Every pending 5s "Refreshed
  // just now" timeout, keyed by server id, so an unmount (or a second
  // refresh of the SAME server before the first timeout fires) can clear
  // it instead of leaking a setState call onto an unmounted component.
  const justRefreshedTimeouts = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  useEffect(() => {
    return () => {
      for (const t of justRefreshedTimeouts.current.values()) clearTimeout(t);
    };
  }, []);
  // Per server, the tools its last Refresh Manifest removed
  // while a shared skill or a security profile still uses them. Kept until
  // dismissed or replaced by that server's next refresh.
  const [removedInUse, setRemovedInUse] = useState<Record<string, RemovedToolInUse[]>>({});
  // OAuth servers whose last Refresh Manifest was refused
  // because the admin has no token of their own — each shows "Connect your
  // account" under its row until the refresh succeeds or it is dismissed.
  const [connectForRefresh, setConnectForRefresh] = useState<Set<string>>(new Set());
  const [wrapperCache, setWrapperCache] = useState<Record<string, WrapperResponse>>({});
  const [wrapperLoadError, setWrapperLoadError] = useState<string | null>(null);

  const deepLinkIdRef = useRef(searchParams.get("server"));

  const load = useCallback(async () => {
    const list = await client.admin.listMcpServers();
    // Environments and the built-in server have their own tabs.
    setServers(list.filter((s) => !HIDDEN_KINDS.has(s.kind)));
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  useAgentNavigateReload(load);

  // Enable / Disable make the save the server's own edit page makes: a local server's PATCH,
  // else the enable and disable endpoints the built-in tools page uses.
  const toggle = useRowEnabledToggle<McpServerResponse>({
    rows: servers,
    apply: async (s, enabled) => {
      if (s.kind === "local") {
        const saved = await client.admin.patchLocalMcpServer(s.id, { enabled });
        return { ...s, enabled: saved.enabled };
      }
      return enabled ? client.admin.enableMcpServer(s.id) : client.admin.disableMcpServer(s.id);
    },
    onChanged: (updated) => {
      setServers((prev) => prev.map((s) => (s.id === updated.id ? updated : s)));
      load().catch(() => {});
    },
  });

  const loadWrapperFor = useCallback(
    async (serverId: string): Promise<WrapperResponse | null> => {
      setWrapperLoadError(null);
      try {
        const all = await client.admin.listWrappers();
        const found = all.find((w) => w.mcp_server_id === serverId) ?? null;
        if (found) setWrapperCache((prev) => ({ ...prev, [serverId]: found }));
        return found;
      } catch (e) {
        setWrapperLoadError(e instanceof Error ? e.message : "Failed to load wrapper");
        return null;
      }
    },
    [client]
  );

  // The native row menu's "Edit" item and the `?server=<id>` deep link
  // (where "Add server" lands after registering a native server)
  // both open the same Edit panel through this one path.
  const openNativeEdit = useCallback((serverId: string) => {
    setActivePanel({ serverId, kind: "edit" });
  }, []);

  useEffect(() => {
    const id = deepLinkIdRef.current;
    if (!id || loading) return;
    const server = servers.find((s) => s.id === id);
    if (!server) return;
    deepLinkIdRef.current = null;
    document.querySelector(`[data-agent-id="${id}"]`)?.scrollIntoView?.({ block: "center" });
    if (server.kind === "wrapper") {
      setActivePanel({ serverId: id, kind: "edit-wrapper" });
      loadWrapperFor(id).catch(() => {});
    } else if (server.kind === "native_mcp") {
      openNativeEdit(id);
    } else {
      document.getElementById(rowMenuTriggerId(id))?.focus();
    }
  }, [servers, loading, loadWrapperFor, openNativeEdit]);

  function focusRowKebab(serverId: string) {
    document.getElementById(rowMenuTriggerId(serverId))?.focus();
  }

  // Reads `activePanel` directly
  // rather than doing the focus-restore side effect INSIDE the
  // setActivePanel updater — updaters must be pure, and React may invoke
  // one twice (e.g. under StrictMode's double-render). No `setTimeout`
  // needed either (unlike UsersPageInner's own `closeReveal`): these
  // panels render via DataTable's `renderBelowRow` (an ADDITIONAL row
  // beneath, never replacing the row itself), so the row's own kebab
  // trigger is never removed from the DOM and is safe to focus
  // synchronously.
  function closePanel() {
    const prev = activePanel;
    setActivePanel(null);
    if (prev) focusRowKebab(prev.serverId);
  }

  function replaceServer(updated: McpServerResponse) {
    setServers((prev) => prev.map((s) => (s.id === updated.id ? updated : s)));
  }

  function handleServerSaved(updated: McpServerResponse) {
    replaceServer(updated);
    closePanel();
  }

  function handleAuthSaved(updated: McpServerResponse) {
    // The Authentication sub-card is a SEPARATE, always-visible surface
    // from the Edit panel above it — saving it updates
    // the row but does not close whatever Edit-panel state is open.
    replaceServer(updated);
    // A server just set to OAuth has no manifest yet (its
    // registration fetch had no token to send) — fetch it now as this
    // admin; with no token of theirs the refresh is refused and the row
    // offers "Connect your account to load its tools".
    if (
      updated.kind === "native_mcp" &&
      updated.auth_type === "oauth" &&
      !updated.manifest_refreshed_at
    ) {
      refreshManifestFor(updated.id).catch(() => {});
    }
  }

  function clearConnectForRefresh(id: string) {
    setConnectForRefresh((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }

  function handleWrapperSaved(updated: WrapperResponse) {
    setWrapperCache((prev) => ({ ...prev, [updated.mcp_server_id]: updated }));
    closePanel();
  }

  async function testConnection(id: string) {
    setActivePanel({ serverId: id, kind: "test-connection" });
    setTestingId(id);
    try {
      const r = await client.admin.testMcpServer(id);
      setTestResults((prev) => ({ ...prev, [id]: r }));
    } finally {
      setTestingId(null);
    }
  }

  // The admin storing/removing THEIR OWN per-user static
  // credential for a per_user server (which never uses a shared key). Reuses
  // the same employee-facing endpoints (`PUT`/`DELETE /api/me/tokens/{id}`)
  // via the client's top-level `setMyCredential`/`disconnectMyToken` — an
  // admin is just a user, so there is no separate admin-only endpoint.
  async function setOwnCredential(id: string, credential: string): Promise<string | undefined> {
    try {
      await client.setMyCredential(id, credential);
    } catch (e) {
      return e instanceof Error ? e.message : "Failed to store credential";
    }
    await testConnection(id);
    return undefined;
  }

  async function removeOwnCredential(id: string): Promise<void> {
    await client.disconnectMyToken(id);
    await testConnection(id);
  }

  /** Resolves true when the page's list was reloaded after the refresh (so
   * the row now carries the new refresh time), false when only the refresh
   * itself succeeded. Throws when the refresh itself failed. */
  async function refreshManifestFor(id: string): Promise<boolean> {
    setRefreshingId(id);
    try {
      let result: Awaited<ReturnType<typeof client.admin.refreshManifest>>;
      try {
        result = await client.admin.refreshManifest(id);
      } catch (e) {
        // Refused until the admin connects their own account
        // to this OAuth server — offer Connect under the row, and hand
        // the reason (not "[object Object]") to whoever shows the error.
        const skip = oauthConnectSkipOf(e);
        if (!skip) throw e;
        setConnectForRefresh((prev) => new Set(prev).add(id));
        throw new Error(skip.message);
      }
      clearConnectForRefresh(id);
      setRemovedInUse((prev) => {
        const { [id]: _previous, ...rest } = prev;
        const removed = result.removed_tools_in_use ?? [];
        return removed.length ? { ...rest, [id]: removed } : rest;
      });
      // The refresh itself succeeded; a failed reload of the page's list
      // only leaves that list stale (as on first load) — never reported as
      // a failed refresh.
      const rowUpdated = await load().then(
        () => true,
        () => false
      );
      setJustRefreshedIds((prev) => new Set(prev).add(id));
      const existing = justRefreshedTimeouts.current.get(id);
      if (existing) clearTimeout(existing);
      justRefreshedTimeouts.current.set(
        id,
        setTimeout(() => {
          justRefreshedTimeouts.current.delete(id);
          setJustRefreshedIds((prev) => {
            const next = new Set(prev);
            next.delete(id);
            return next;
          });
        }, 5000)
      );
      return rowUpdated;
    } finally {
      setRefreshingId(null);
    }
  }

  function openWrapperPanel(
    server: McpServerResponse,
    kind: "edit-wrapper" | "test-operation" | "refresh-spec"
  ) {
    setActivePanel({ serverId: server.id, kind });
    if (!wrapperCache[server.id]) loadWrapperFor(server.id).catch(() => {});
  }

  function handleDeleted() {
    if (!deleting) return;
    setServers((prev) => prev.filter((s) => s.id !== deleting.id));
    setActivePanel((prev) => (prev?.serverId === deleting.id ? null : prev));
    setDeleting(null);
  }

  async function openRemoveLocal(id: string) {
    setRemovingLocalError(null);
    try {
      const detail = await client.admin.getLocalMcpServer(id);
      setRemovingLocal(detail);
    } catch (e) {
      setRemovingLocalError(e instanceof Error ? e.message : "Failed to load server");
    }
  }

  function handleLocalRemoved() {
    if (!removingLocal) return;
    setServers((prev) => prev.filter((s) => s.id !== removingLocal.id));
    setRemovingLocal(null);
  }

  const filtered = servers
    .filter((s) => kindFilter === "all" || s.kind === kindFilter)
    .filter((s) => matchesSearch(s, search));

  const columns: DataTableColumn<McpServerResponse>[] = [
    {
      key: "server",
      header: "Server",
      render: (s) => (
        <div className="flex flex-col py-1">
          <span style={{ color: "var(--color-text-primary)" }}>{s.display_name}</span>
          <span className="font-mono text-xs" style={{ color: "var(--color-text-muted)" }}>
            {s.kind === "local" ? "local process" : (s.base_url ?? "—")}
          </span>
          {/* Shared personas attaching it. */}
          {(s.persona_count ?? 0) > 0 && (
            <span
              className="text-xs"
              data-agent-id={`mcp-server-persona-count-${s.id}`}
              style={{ color: "var(--color-text-secondary)" }}
            >
              Attached to {s.persona_count} persona{s.persona_count === 1 ? "" : "s"}
            </span>
          )}
        </div>
      ),
    },
    {
      key: "kind",
      header: "Kind",
      render: (s) => <Pill variant="muted">{KIND_LABEL[s.kind] ?? s.kind}</Pill>,
    },
    {
      key: "auth",
      header: "Auth",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (s) => (
        <span className="flex flex-col items-start gap-1 whitespace-nowrap">
          {authTypeLabel(s.auth_type)}
          {/* A wrapper using one shared API key with none stored: its calls are refused. */}
          {s.needs_key && (
            <span data-agent-id={`mcp-server-needs-key-${s.id}`}>
              <Pill variant="error">Needs a key</Pill>
            </span>
          )}
        </span>
      ),
    },
    {
      key: "status",
      header: "Status",
      render: (s) => (
        <Pill variant={s.enabled ? "success" : "error"}>{s.enabled ? "Enabled" : "Disabled"}</Pill>
      ),
    },
    {
      key: "manifest",
      header: "Manifest",
      render: (s) => {
        // Local: a declared manifest, nothing to refresh.
        if (s.kind === "local") {
          return <span style={{ color: "var(--color-text-muted)" }}>—</span>;
        }
        if (justRefreshedIds.has(s.id)) {
          return <Pill variant="success">Refreshed just now</Pill>;
        }
        if (!s.manifest_refreshed_at) {
          return <span style={{ color: "var(--color-text-muted)" }}>Never</span>;
        }
        // A native row whose manifest has been fetched leads
        // with its tool count ("12 tools · Today 09:14"); wrapper rows
        // (tool_count is always null for them) are unchanged.
        const when = formatManifestDate(s.manifest_refreshed_at);
        return (
          <span style={{ color: "var(--color-text-secondary)" }}>
            {s.kind === "native_mcp" && s.tool_count != null
              ? `${toolCountLabel(s.tool_count)} · ${when}`
              : when}
          </span>
        );
      },
    },
  ];

  // Every kind's row menu offers "View tools".
  function viewToolsItem(s: McpServerResponse): RowMenuItem {
    return {
      label: "View tools",
      dataAgentId: `btn-view-tools-${s.id}`,
      onSelect: () => setActivePanel({ serverId: s.id, kind: "view-tools" }),
    };
  }

  // Disable on an enabled row, Enable on a disabled one; sits above Delete / Remove.
  function toggleItem(s: McpServerResponse, separatorBefore: boolean): RowMenuItem {
    return s.enabled
      ? {
          label: "Disable",
          dataAgentId: `btn-disable-mcp-server-${s.id}`,
          disabled: toggle.isBusy(s.id),
          separatorBefore,
          onSelect: () => toggle.askDisable(s),
        }
      : {
          label: "Enable",
          dataAgentId: `btn-enable-mcp-server-${s.id}`,
          disabled: toggle.isBusy(s.id),
          separatorBefore,
          onSelect: () => {
            toggle.enable(s);
          },
        };
  }

  function rowMenuItemsFor(s: McpServerResponse): RowMenuItem[] {
    if (s.kind === "local") {
      return [
        {
          label: "Edit",
          dataAgentId: `btn-edit-local-server-${s.id}`,
          onSelect: () => router.push(`/admin/tools/mcp-servers/local/${s.id}/edit`),
        },
        viewToolsItem(s),
        toggleItem(s, true),
        {
          label: "Remove",
          dataAgentId: `btn-remove-local-server-${s.id}`,
          danger: true,
          onSelect: () => openRemoveLocal(s.id),
        },
      ];
    }
    if (s.kind === "wrapper") {
      return [
        {
          label: "Edit wrapper",
          dataAgentId: `btn-edit-wrapper-${s.id}`,
          onSelect: () => openWrapperPanel(s, "edit-wrapper"),
        },
        viewToolsItem(s),
        {
          label: "Test operation",
          dataAgentId: `btn-test-wrapper-operation-${s.id}`,
          onSelect: () => openWrapperPanel(s, "test-operation"),
        },
        {
          label: "Refresh spec",
          dataAgentId: `btn-refresh-spec-${s.id}`,
          onSelect: () => openWrapperPanel(s, "refresh-spec"),
        },
        toggleItem(s, true),
      ];
    }
    // native_mcp (and any unknown kind).
    return [
      {
        label: "Edit",
        dataAgentId: `btn-edit-server-${s.id}`,
        onSelect: () => openNativeEdit(s.id),
      },
      viewToolsItem(s),
      {
        label: "Refresh Manifest",
        dataAgentId: `btn-refresh-manifest-${s.id}`,
        disabled: refreshingId === s.id,
        onSelect: () => {
          refreshManifestFor(s.id).catch(() => {});
        },
      },
      {
        label: "Test Connection",
        dataAgentId: `btn-test-mcp-server-${s.id}`,
        onSelect: () => testConnection(s.id),
      },
      toggleItem(s, true),
      {
        label: "Delete",
        dataAgentId: `btn-delete-mcp-server-${s.id}`,
        danger: true,
        onSelect: () => setDeleting(s),
      },
    ];
  }

  function dismissRemovedInUse(id: string) {
    setRemovedInUse((prev) => {
      const { [id]: _dismissed, ...rest } = prev;
      return rest;
    });
  }

  function renderBelowRow(s: McpServerResponse) {
    const removed = removedInUse[s.id];
    const needsConnect = connectForRefresh.has(s.id);
    const panel = renderPanelBelowRow(s);
    const refusal = toggle.refusals[s.id];
    if (!removed && !needsConnect && !panel && !refusal) return null;
    return (
      <>
        {refusal && (
          <RowToggleRefusal
            id={s.id}
            refusal={refusal}
            link={null}
            onDismiss={() => toggle.dismissRefusal(s.id)}
          />
        )}
        {needsConnect && (
          <OwnAdminOAuthConnect
            server={s}
            onConnected={() => refreshManifestFor(s.id)}
            onDismiss={() => clearConnectForRefresh(s.id)}
          />
        )}
        {removed && (
          <RemovedToolsInUseWarning
            serverId={s.id}
            removed={removed}
            onDismiss={() => dismissRemovedInUse(s.id)}
          />
        )}
        {panel}
      </>
    );
  }

  function renderPanelBelowRow(s: McpServerResponse) {
    if (activePanel?.serverId !== s.id) return null;

    if (activePanel.kind === "edit") {
      // The "Authentication"
      // sub-card used to render as a SIBLING of the InlinePanel, outside
      // useInlineFocusTrap's own container — Tab from the panel's last
      // control wrapped straight back to Name instead of ever reaching
      // it, and it had no other entry point (closing the panel unmounted
      // it too, being conditioned on the same activePanel.kind==="edit").
      // Rendering it as part of the SAME InlinePanel's children puts it
      // inside the ONE focus trap this row's Edit state already has —
      // Tab now reaches it (and, through it, SwitchAuthTypeModal, since
      // that dialog is only ever reached by clicking through to this
      // card) before wrapping back to the top.
      return (
        <InlinePanel key="edit" title="Edit MCP Server" onClose={closePanel} dirty={editDirty}>
          <div className="flex flex-col gap-6">
            <NativeEditPanel
              server={s}
              onCancel={closePanel}
              onSaved={handleServerSaved}
              onDirtyChange={setEditDirty}
            />
            <div className="border-t pt-6" style={{ borderColor: "var(--color-border-dark)" }}>
              <AuthConfigSection key={s.id} server={s} onSaved={handleAuthSaved} />
            </div>
          </div>
        </InlinePanel>
      );
    }

    if (activePanel.kind === "view-tools") {
      return (
        <McpServerToolsPanel
          key="view-tools"
          server={s}
          onClose={closePanel}
          onRefresh={s.kind === "native_mcp" ? () => refreshManifestFor(s.id) : undefined}
          refreshing={refreshingId === s.id}
        />
      );
    }

    if (activePanel.kind === "test-connection") {
      return (
        <InlinePanel key="test-connection" title="Test Connection" onClose={closePanel}>
          {testingId === s.id ? (
            <div
              className="flex items-center gap-2 text-sm"
              style={{ color: "var(--color-text-muted)" }}
            >
              <Loader2 size={14} className="animate-spin" /> Testing…
            </div>
          ) : (
            <>
              <TestResultBadge result={testResults[s.id] ?? null} />
              {testResults[s.id]?.needs_admin_oauth_connect && (
                <OwnAdminOAuthConnect server={s} onConnected={() => testConnection(s.id)} />
              )}
              <OwnAdminCredentialInline
                server={s}
                testResult={testResults[s.id] ?? null}
                onSetCredential={(credential) => setOwnCredential(s.id, credential)}
                onRemoveCredential={() => removeOwnCredential(s.id)}
              />
            </>
          )}
        </InlinePanel>
      );
    }

    const wrapper = wrapperCache[s.id];
    const wrapperLoading = !wrapper && !wrapperLoadError;

    // `key={activePanel.kind}` on EVERY panel kind below AND on
    // "edit"/"test-connection" above — without it, switching from one
    // panel kind to ANOTHER on the SAME row (e.g. Edit -> Test
    // Connection, or Test operation -> Refresh spec) reuses the same
    // `InlinePanel` component instance, so its mount-time focus effect
    // never reruns at all; `contentReady` (the OTHER half of the async-
    // panel fix) additionally covers the loading spinner -> real-content
    // transition WITHIN one mount, for the three panels that need it.
    if (activePanel.kind === "edit-wrapper") {
      return (
        <InlinePanel
          key="edit-wrapper"
          title="Edit wrapper"
          onClose={closePanel}
          contentReady={!wrapperLoading}
          dirty={editDirty}
        >
          {wrapperLoading ? (
            <Loader2
              size={18}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
            />
          ) : !wrapper ? (
            <p className="text-xs" style={{ color: "var(--color-error)" }}>
              {wrapperLoadError ?? "Failed to load wrapper."}
            </p>
          ) : (
            <ManualWrapperForm
              initial={wrapper}
              onSaved={handleWrapperSaved}
              onCancel={closePanel}
              onDirtyChange={setEditDirty}
            />
          )}
        </InlinePanel>
      );
    }

    if (activePanel.kind === "test-operation") {
      return (
        <InlinePanel
          key="test-operation"
          title={`Test operation — ${s.display_name}`}
          onClose={closePanel}
          contentReady={!wrapperLoading}
        >
          {wrapperLoading ? (
            <Loader2
              size={18}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
            />
          ) : !wrapper ? (
            <p className="text-xs" style={{ color: "var(--color-error)" }}>
              {wrapperLoadError ?? "Failed to load wrapper."}
            </p>
          ) : (
            <WrapperOperationTestPanel wrapper={wrapper} />
          )}
        </InlinePanel>
      );
    }

    // "refresh-spec"
    return (
      <InlinePanel
        key="refresh-spec"
        title={`Refresh spec — ${s.display_name}`}
        onClose={closePanel}
        contentReady={!wrapperLoading}
      >
        {wrapperLoading ? (
          <Loader2
            size={18}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        ) : !wrapper ? (
          <p className="text-xs" style={{ color: "var(--color-error)" }}>
            {wrapperLoadError ?? "Failed to load wrapper."}
          </p>
        ) : typeof wrapper.base_config.spec_url !== "string" ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            This wrapper has no spec URL configured — nothing to refresh from.
          </p>
        ) : (
          <RefreshSpecDiffPanel
            wrapper={wrapper}
            onApplied={handleWrapperSaved}
            onCancel={closePanel}
          />
        )}
      </InlinePanel>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="MCP servers"
        description="Connections to external tool providers — native MCP servers, local processes and API wrappers."
        actions={
          <Btn
            variant="primary"
            data-agent-id="btn-add-mcp-server"
            onClick={() => router.push("/admin/tools/mcp-servers/new")}
          >
            <Plus size={13} /> Add server
          </Btn>
        }
      />

      <FilterRow
        search={{
          value: search,
          onChange: setSearch,
          placeholder: "Search servers…",
          "aria-label": "Search MCP servers",
        }}
        count={`${filtered.length} server${filtered.length === 1 ? "" : "s"}`}
      >
        <SegmentedControl
          options={kindFilterOptions}
          value={kindFilter}
          onChange={setKindFilter}
          aria-label="Filter by kind"
        />
      </FilterRow>

      <DataTable
        aria-label="MCP servers"
        columns={columns}
        rows={filtered}
        getRowId={(s) => s.id}
        rowMenu={rowMenuItemsFor}
        rowMenuLabel={(s) => `Actions for ${s.display_name}`}
        page={1}
        pageSize={Math.max(filtered.length, 1)}
        totalCount={filtered.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage="No servers registered."
        emptyAction={{
          label: "Add server",
          onClick: () => router.push("/admin/tools/mcp-servers/new"),
        }}
        renderBelowRow={renderBelowRow}
      />

      {toggle.disabling && (
        <DisableToolModal
          name={toggle.disabling.display_name}
          onCancel={toggle.cancelDisable}
          onConfirm={toggle.confirmDisable}
        />
      )}

      {deleting && (
        <DeleteMcpServerModal
          server={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={handleDeleted}
        />
      )}

      {removingLocalError && !removingLocal && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-error)" }}>
          {removingLocalError}
        </p>
      )}

      {removingLocal && (
        <RemoveLocalServerModal
          server={removingLocal}
          onClose={() => setRemovingLocal(null)}
          onDeleted={handleLocalRemoved}
        />
      )}
    </div>
  );
}
