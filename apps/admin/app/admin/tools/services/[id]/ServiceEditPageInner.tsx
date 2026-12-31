"use client";

import type { ServiceResponse, ServiceRevisionSummary } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { TabStrip } from "@/app/admin/_components/TabStrip";
import { DefinitionSettingsCard } from "@/app/admin/tools/_components/DefinitionSettingsCard";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { AGENT_NAVIGATE_EVENT, type AgentNavigateDetail } from "@/lib/agentEvents";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { editableSource } from "@/lib/launchSpec";
import { isStdioMcp } from "@/lib/services";
import { DefinitionUpdateNote } from "../../_components/DefinitionUpdateNote";
import { ExportDefinitionPanel } from "../../_components/ExportDefinitionPanel";
import { useRetainedUpdate } from "../../_components/useRetainedUpdate";
import { DeleteServiceModal } from "../_components/DeleteServiceModal";
import { PublishRevisionModal } from "../_components/PublishRevisionModal";
import { ServiceAuthTab } from "../_components/ServiceAuthTab";
import { type LineRequest, ServiceCodeTab } from "../_components/ServiceCodeTab";
import { ServiceHeader } from "../_components/ServiceHeader";
import { ServiceNetworkTab } from "../_components/ServiceNetworkTab";
import { ServicePackagesTab } from "../_components/ServicePackagesTab";
import { ServiceSecretsTab } from "../_components/ServiceSecretsTab";
import { ServiceSettingsTab } from "../_components/ServiceSettingsTab";
import { ServiceStatusTab } from "../_components/ServiceStatusTab";
import { ServiceToolsTab } from "../_components/ServiceToolsTab";
import { ServiceTryTab } from "../_components/ServiceTryTab";
import { ServiceVersionsTab } from "../_components/ServiceVersionsTab";
import { useServicePolling } from "../_components/useServicePolling";

export const TAB_QUERY_PARAM = "tab";
const TAB_ID_PREFIX = "service";

const TABS = [
  { key: "code", label: "Code" },
  { key: "packages", label: "Packages" },
  { key: "network", label: "Network" },
  { key: "auth", label: "Auth" },
  { key: "settings", label: "Settings" },
  { key: "tools", label: "Tools" },
  { key: "secrets", label: "Secrets" },
  { key: "versions", label: "Versions" },
  { key: "try", label: "Try it" },
  { key: "status", label: "Status" },
] as const;

type TabKey = (typeof TABS)[number]["key"];
/** The tabs with a form that holds unsaved edits: mounted all the time, so a switch loses nothing. */
type FormTab = "code" | "packages" | "network" | "auth" | "settings";

/** The tabs a service shows: Tools (the per-tool settings) only for an existing MCP server. */
function tabsOf(service: ServiceResponse | null) {
  return TABS.filter((t) => t.key !== "tools" || (service !== null && isStdioMcp(service)));
}

/** The tab a `?tab=` value names (among *tabs*); anything else is the first. */
function tabOf(value: string | null, tabs: ReturnType<typeof tabsOf>): TabKey {
  return tabs.find((t) => t.key === value)?.key ?? tabs[0].key;
}

/**
 * `/admin/tools/services/[id]`: one service.
 *
 * **Draft, then Publish.** Saving the code or the packages writes a new,
 * unpublished version; its tools are extracted in the background (the page
 * re-reads the service while that runs). Employees keep calling the
 * published version until the admin publishes another from the header or the
 * Versions tab; a rollback is publishing an older version. The Network, Auth
 * and Settings tabs and the Secrets are not versioned: they apply from the
 * next call.
 *
 * The tabs are views of this one page, the selected one in the URL
 * (`?tab=`, written with `history.replaceState` like Admin -> Models). The
 * Code, Packages, Network, Auth and Settings tabs stay mounted while hidden
 * and the code text lives here, so unsaved edits survive a tab switch; the
 * Secrets, Versions, Try it and Status tabs mount only while open (Status
 * polls its containers only then). When the admin assistant navigates here
 * the service is re-read; unsaved edits are kept and a notice says so.
 */
export function ServiceEditPageInner({ serviceId }: { serviceId: string }) {
  const client = useClient();
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [service, setService] = useState<ServiceResponse | null>(null);
  const tabs = tabsOf(service);
  const selected = tabOf(searchParams.get(TAB_QUERY_PARAM), tabs);

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [source, setSource] = useState("");
  const [dirtyTabs, setDirtyTabs] = useState<Record<Exclude<FormTab, "code">, boolean>>({
    packages: false,
    network: false,
    auth: false,
    settings: false,
  });
  // Bumped when the assistant navigates here and nothing is unsaved, so the
  // forms (which keep their own drafts) start over from the reloaded service.
  const [reloadTick, setReloadTick] = useState(0);
  const [staleNotice, setStaleNotice] = useState(false);
  const [lineRequest, setLineRequest] = useState<LineRequest | null>(null);
  const lineNonce = useRef(0);
  const [publishing, setPublishing] = useState<ServiceRevisionSummary | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [tryVersionId, setTryVersionId] = useState("draft");
  const [loadedNote, setLoadedNote] = useState<string | null>(null);
  const seeded = useRef(false);

  const codeDirty = service !== null && source !== editableSource(service);
  const anyDirty = codeDirty || Object.values(dirtyTabs).some(Boolean);
  const dirtyRef = useRef(false);
  dirtyRef.current = anyDirty;

  const load = useCallback(async () => {
    try {
      const next = await client.admin.getService(serviceId);
      setService(next);
      setLoadError(null);
      return next;
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load the service"));
      return null;
    } finally {
      setLoading(false);
    }
  }, [client, serviceId]);

  useEffect(() => {
    load()
      .then((next) => {
        if (next && !seeded.current) {
          seeded.current = true;
          setSource(editableSource(next));
        }
      })
      .catch(() => {});
  }, [load]);

  useAgentNavigateReload(async () => {
    const next = await load();
    if (!next) return;
    if (dirtyRef.current) {
      setStaleNotice(true);
    } else {
      setStaleNotice(false);
      setSource(editableSource(next));
      setReloadTick((t) => t + 1);
    }
  });

  // The tab is written with the browser's own `history.replaceState`, which
  // the App Router integrates (`useSearchParams` follows it); see Admin ->
  // Models for why not `router.replace`.
  const selectTab = useCallback(
    (key: string) => {
      window.history.replaceState(null, "", `${pathname}?${TAB_QUERY_PARAM}=${key}`);
    },
    [pathname]
  );

  // The Admin Assistant navigates here with `?tab=<tab>`: follow the tab its route names.
  useEffect(() => {
    function onAgentNavigate(e: Event) {
      const route = (e as CustomEvent<AgentNavigateDetail>).detail?.route;
      if (!route) return;
      const url = new URL(route, window.location.origin);
      const tab = url.searchParams.get(TAB_QUERY_PARAM);
      if (url.pathname === pathname && tab && TABS.some((t) => t.key === tab)) selectTab(tab);
    }
    window.addEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
    return () => window.removeEventListener(AGENT_NAVIGATE_EVENT, onAgentNavigate);
  }, [pathname, selectTab]);

  const polling = useServicePolling(service, setService);

  const goToLine = useCallback(
    (line: number) => {
      lineNonce.current += 1;
      setLineRequest({ line, nonce: lineNonce.current });
      selectTab("code");
    },
    [selectTab]
  );
  const lineHandled = useCallback((nonce: number) => {
    setLineRequest((r) => (r?.nonce === nonce ? null : r));
  }, []);

  const setTabDirty = useCallback(
    (tab: Exclude<FormTab, "code">) => (dirty: boolean) =>
      setDirtyTabs((d) => (d[tab] === dirty ? d : { ...d, [tab]: dirty })),
    []
  );

  const refresh = useCallback(() => {
    load().catch(() => {});
  }, [load]);

  // An update from the definition replaced the draft's code and packages (and maybe live
  // settings): reload and start the editor and its forms over from the server's copy.
  const updateOffer = useRetainedUpdate(service?.update_available);
  const afterDefinitionUpdate = useCallback(async () => {
    const next = await load();
    if (next) {
      setSource(editableSource(next));
      setReloadTick((t) => t + 1);
    }
  }, [load]);

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  if (!service) {
    return (
      <div className="flex-1 p-8 text-sm" style={{ color: "var(--color-error)" }}>
        {loadError ?? "Service not found."}
      </div>
    );
  }

  const marked = (key: TabKey) =>
    key === "code" ? codeDirty : key in dirtyTabs && dirtyTabs[key as Exclude<FormTab, "code">];

  // An imported OAuth service has no client yet (a definition never carries one).
  const oauthClientMissing = service.auth_type === "oauth" && !service.oauth_client_id;

  const panel = (key: TabKey, children: React.ReactNode, hideWhenInactive = true) => (
    <div
      role="tabpanel"
      id={`${TAB_ID_PREFIX}-panel-${key}`}
      aria-labelledby={`${TAB_ID_PREFIX}-tab-${key}`}
      hidden={hideWhenInactive && selected !== key}
    >
      {children}
    </div>
  );

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <div className="mx-auto flex w-full flex-col gap-5" style={{ maxWidth: 960 }}>
        <ServiceHeader
          service={service}
          onPublish={() => service.draft_revision && setPublishing(service.draft_revision)}
          onExport={() => setExporting((open) => !open)}
          notice={
            staleNotice ? (
              <span
                role="status"
                data-testid="service-stale-notice"
                style={{ color: "var(--color-warning)" }}
              >
                The assistant changed this service. Your unsaved edits are kept. Saving will
                overwrite its change; reload to see it.
              </span>
            ) : undefined
          }
        />

        {exporting && (
          <ExportDefinitionPanel
            kind="service"
            recordId={service.id}
            displayName={service.display_name}
            importedVersion={service.imported_from?.definition_version}
            publishedRevisionId={service.published_revision?.id}
            onClose={() => setExporting(false)}
          />
        )}

        {updateOffer && (
          <DefinitionUpdateNote
            kind="service"
            serverId={service.id}
            update={updateOffer}
            onChanged={() => void afterDefinitionUpdate()}
          />
        )}

        {oauthClientMissing && (
          <p
            role="status"
            data-testid="service-oauth-client-missing"
            className="text-sm"
            style={{ color: "var(--color-warning)" }}
          >
            This service has no OAuth client yet. Enter the client id and secret on the Auth tab
            before enabling it.
          </p>
        )}

        <TabStrip
          aria-label="Service sections"
          idPrefix={TAB_ID_PREFIX}
          selected={selected}
          onSelect={selectTab}
          tabs={tabs.map((t) => ({
            key: t.key,
            label: t.label,
            marked: marked(t.key),
            attention: t.key === "auth" && oauthClientMissing,
          }))}
        />

        {panel(
          "code",
          <div className="flex flex-col gap-3">
            {loadedNote && (
              <p
                role="status"
                data-testid="service-loaded-note"
                className="text-xs"
                style={{ color: "var(--color-text-secondary)" }}
              >
                {loadedNote}
              </p>
            )}
            <ServiceCodeTab
              key={`code:${reloadTick}`}
              service={service}
              source={source}
              onSourceChange={(next) => {
                setSource(next);
                setLoadedNote(null);
              }}
              active={selected === "code"}
              lineRequest={lineRequest}
              onLineHandled={lineHandled}
              onSaved={(saved) => {
                setService(saved);
                setStaleNotice(false);
                setLoadedNote(null);
              }}
              onGoToLine={goToLine}
              polling={polling}
              onRefresh={refresh}
            />
          </div>
        )}
        {panel(
          "packages",
          <ServicePackagesTab
            key={`packages:${reloadTick}`}
            service={service}
            onSaved={setService}
            onDirtyChange={setTabDirty("packages")}
            onOpenStatus={() => selectTab("status")}
          />
        )}
        {panel(
          "network",
          <ServiceNetworkTab
            key={`network:${reloadTick}`}
            service={service}
            onSaved={setService}
            onDirtyChange={setTabDirty("network")}
          />
        )}
        {panel(
          "auth",
          <ServiceAuthTab
            key={`auth:${reloadTick}`}
            service={service}
            onSaved={setService}
            onDirtyChange={setTabDirty("auth")}
          />
        )}
        {panel(
          "settings",
          <div className="flex flex-col gap-4">
            <DefinitionSettingsCard
              key={`definition-settings:${reloadTick}`}
              kind="services"
              recordId={service.id}
              onChanged={refresh}
            />
            <ServiceSettingsTab
              key={`settings:${reloadTick}`}
              service={service}
              onSaved={setService}
              onDirtyChange={setTabDirty("settings")}
              onDelete={() => setDeleting(true)}
              onToolChanged={refresh}
            />
          </div>
        )}
        {selected === "tools" &&
          panel("tools", <ServiceToolsTab service={service} onChanged={refresh} />, false)}
        {selected === "secrets" &&
          panel("secrets", <ServiceSecretsTab service={service} onChanged={refresh} />, false)}
        {selected === "versions" &&
          panel(
            "versions",
            <ServiceVersionsTab
              service={service}
              onPublish={setPublishing}
              onLoadIntoEditor={(text, revision) => {
                setSource(text);
                setLoadedNote(
                  `Loaded the code of version ${revision.number} into the editor. It is not saved: save it to make a new version.`
                );
                selectTab("code");
              }}
              onTry={(revision) => {
                setTryVersionId(revision.id);
                selectTab("try");
              }}
            />,
            false
          )}
        {selected === "try" &&
          panel(
            "try",
            <ServiceTryTab
              service={service}
              versionId={tryVersionId}
              onVersionChange={setTryVersionId}
            />,
            false
          )}
        {selected === "status" &&
          panel(
            "status",
            <ServiceStatusTab
              service={service}
              onChanged={refresh}
              onGoToLine={goToLine}
              onOpenTab={selectTab}
            />,
            false
          )}
      </div>

      {publishing && (
        <PublishRevisionModal
          service={service}
          revision={publishing}
          tools={publishing.id === service.draft_revision?.id ? service.tools : undefined}
          onClose={() => setPublishing(null)}
          onPublished={(updated) => {
            setService(updated);
            setPublishing(null);
          }}
        />
      )}
      {deleting && (
        <DeleteServiceModal
          service={service}
          onClose={() => setDeleting(false)}
          onDeleted={() => router.push("/admin/tools/services")}
        />
      )}
    </div>
  );
}
