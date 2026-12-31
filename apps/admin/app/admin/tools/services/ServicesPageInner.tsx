"use client";

import type { ServiceResponse } from "@collhive/types";
import { Library, Plus, Upload } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { McpServerToolsPanel } from "@/app/admin/_components/McpServerToolsPanel";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import type { RowMenuItem } from "@/app/admin/_components/RowMenu";
import { rowMenuTriggerId } from "@/app/admin/_components/RowMenu";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { parseStartParam } from "@/lib/definitionSources";
import { runtimeLabel, serviceTabForRefusal, versionLabel } from "@/lib/services";
import { DisableToolModal } from "../_components/DisableToolModal";
import { ImportDefinitionPanel } from "../_components/ImportDefinitionPanel";
import { RowToggleRefusal } from "../_components/RowToggleRefusal";
import { RunnerFilterNote } from "../_components/RunnerFilterNote";
import { StartFromDefinitionPanel } from "../_components/StartFromDefinitionPanel";
import { useRowEnabledToggle } from "../_components/useRowEnabledToggle";
import { DeleteServiceModal } from "./_components/DeleteServiceModal";
import { ServiceStatusBadges } from "./_components/ServiceStatusBadges";

const NEW_ROUTE = "/admin/tools/services/new";

/**
 * The admin Services page: every service, with its runtime,
 * the version employees call (or "Not published"), its state and the secrets
 * it still misses. Each row links to its page; the row menu edits, views the
 * tools employees get (the shared View tools panel) or deletes (a plain
 * `ConfirmModal`, which shows a 409's blockers inline). A service is also an
 * MCP server (`kind: "service"`), which is how personas attach it and
 * security profiles name it.
 */
export function ServicesPageInner() {
  const client = useClient();
  const router = useRouter();
  // ?start=<source id>:<definition id> (the Definitions panel of a source) opens
  // Start from a definition on that definition.
  const params = useSearchParams();
  const start = parseStartParam(params.get("start"));
  // ?runner=<id> (System -> Sandbox runners' "In use" links) shows only the records on it.
  const runnerFilter = params.get("runner");
  const [services, setServices] = useState<ServiceResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [viewingTools, setViewingTools] = useState<ServiceResponse | null>(null);
  const [deleting, setDeleting] = useState<ServiceResponse | null>(null);
  const [importing, setImporting] = useState(false);
  const [starting, setStarting] = useState(start !== null);

  const load = useCallback(async () => {
    try {
      setServices(await client.admin.listServices());
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load services"));
    }
  }, [client]);

  useEffect(() => {
    load().finally(() => setLoading(false));
  }, [load]);

  useAgentNavigateReload(load);

  // Enable / Disable save exactly what the Settings tab's Enabled switch saves.
  const toggle = useRowEnabledToggle<ServiceResponse>({
    rows: services,
    apply: (s, enabled) => client.admin.patchService(s.id, { enabled }),
    onChanged: (updated) => {
      setServices((prev) => prev.map((s) => (s.id === updated.id ? updated : s)));
      load();
    },
  });

  function closeTools() {
    const prev = viewingTools;
    setViewingTools(null);
    if (prev) document.getElementById(rowMenuTriggerId(prev.id))?.focus();
  }

  function renderBelowRow(service: ServiceResponse) {
    const refusal = toggle.refusals[service.id];
    const tab = refusal ? serviceTabForRefusal(refusal.code, refusal.field) : null;
    const panel =
      viewingTools?.id === service.id ? (
        <McpServerToolsPanel
          key={service.id}
          server={{ id: service.id, display_name: service.display_name, kind: "service" }}
          onClose={closeTools}
        />
      ) : null;
    if (!refusal && !panel) return null;
    return (
      <>
        {refusal && (
          <RowToggleRefusal
            id={service.id}
            refusal={refusal}
            link={
              tab
                ? { href: `/admin/tools/services/${service.id}?tab=${tab.tab}`, label: tab.label }
                : null
            }
            onDismiss={() => toggle.dismissRefusal(service.id)}
          />
        )}
        {panel}
      </>
    );
  }

  const shown = runnerFilter ? services.filter((s) => s.runner?.id === runnerFilter) : services;
  const filterName =
    services.find((s) => s.runner?.id === runnerFilter)?.runner?.display_name ?? "that runner";

  const columns: DataTableColumn<ServiceResponse>[] = [
    {
      key: "service",
      header: "Service",
      render: (s) => (
        <div className="flex flex-col py-1">
          <Link
            href={`/admin/tools/services/${s.id}`}
            data-agent-id={`service-link-${s.id}`}
            className="hover:underline"
            style={{ color: "var(--color-text-primary)" }}
          >
            {s.display_name}
          </Link>
        </div>
      ),
    },
    {
      key: "runtime",
      header: "Runtime",
      render: (s) => <Pill variant="muted">{runtimeLabel(s.runtime)}</Pill>,
    },
    {
      key: "version",
      header: "Version",
      render: (s) =>
        s.published_revision ? (
          <span className="whitespace-nowrap font-mono text-xs">
            {versionLabel(s.published_revision.number)}
          </span>
        ) : (
          <span className="whitespace-nowrap text-xs" style={{ color: "var(--color-text-muted)" }}>
            Not published
          </span>
        ),
    },
    {
      key: "status",
      header: "Status",
      render: (s) => <ServiceStatusBadges service={s} />,
    },
    {
      key: "secrets",
      header: "Secrets",
      render: (s) => {
        const missing = s.missing_secrets ?? [];
        return (
          <span className="flex flex-wrap items-center gap-1">
            {missing.length > 0 ? (
              <span title={`Missing: ${missing.join(", ")}`}>
                <Pill variant="warn">{missing.length} missing</Pill>
              </span>
            ) : null}
            {s.needs_setup ? <Pill variant="warn">Needs setup</Pill> : null}
          </span>
        );
      },
    },
  ];

  function rowMenuItemsFor(s: ServiceResponse): RowMenuItem[] {
    return [
      {
        label: "Edit",
        dataAgentId: `btn-edit-service-${s.id}`,
        onSelect: () => router.push(`/admin/tools/services/${s.id}`),
      },
      {
        label: "View tools",
        dataAgentId: `btn-view-tools-${s.id}`,
        onSelect: () => setViewingTools(s),
      },
      s.enabled
        ? {
            label: "Disable",
            dataAgentId: `btn-disable-service-${s.id}`,
            disabled: toggle.isBusy(s.id),
            separatorBefore: true,
            onSelect: () => toggle.askDisable(s),
          }
        : {
            label: "Enable",
            dataAgentId: `btn-enable-service-${s.id}`,
            disabled: toggle.isBusy(s.id),
            separatorBefore: true,
            onSelect: () => {
              toggle.enable(s);
            },
          },
      {
        label: "Delete",
        dataAgentId: `btn-delete-service-${s.id}`,
        danger: true,
        onSelect: () => setDeleting(s),
      },
    ];
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Services"
        description={
          <>
            Tools you write once, in Python or Node.js, and CollHive runs as each employee in a
            sandbox. Attach one to a persona like an MCP server.
          </>
        }
        actions={
          <div className="flex items-center gap-2">
            <Btn
              variant="secondary"
              data-agent-id="btn-start-from-definition"
              icon={<Library size={13} />}
              aria-expanded={starting}
              onClick={() => {
                setImporting(false);
                setStarting((open) => !open);
              }}
            >
              Start from a definition
            </Btn>
            <Btn
              variant="secondary"
              data-agent-id="btn-import-definition"
              icon={<Upload size={13} />}
              aria-expanded={importing}
              onClick={() => {
                setStarting(false);
                setImporting((open) => !open);
              }}
            >
              Import definition
            </Btn>
            <Btn
              data-agent-id="btn-new-service"
              icon={<Plus size={13} />}
              onClick={() => router.push(NEW_ROUTE)}
            >
              New service
            </Btn>
          </div>
        }
      />

      {starting && (
        <StartFromDefinitionPanel
          kind="service"
          initialPick={start}
          onClose={() => setStarting(false)}
          onUsed={(route) => router.push(route)}
        />
      )}

      {importing && (
        <ImportDefinitionPanel
          onClose={() => setImporting(false)}
          onImported={(route) => router.push(route)}
        />
      )}

      {loadError && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      )}

      {runnerFilter && (
        <RunnerFilterNote kind="services" runnerName={filterName} allHref="/admin/tools/services" />
      )}

      <DataTable
        aria-label="Services"
        columns={columns}
        rows={shown}
        getRowId={(s) => s.id}
        rowMenu={rowMenuItemsFor}
        renderBelowRow={renderBelowRow}
        rowMenuLabel={(s) => `Actions for ${s.display_name}`}
        page={1}
        pageSize={Math.max(shown.length, 1)}
        totalCount={shown.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage="No services yet. A service is a tool you write once and CollHive runs as each employee."
        emptyAction={{ label: "New service", onClick: () => router.push(NEW_ROUTE) }}
      />

      {toggle.disabling && (
        <DisableToolModal
          name={toggle.disabling.display_name}
          onCancel={toggle.cancelDisable}
          onConfirm={toggle.confirmDisable}
        />
      )}

      {deleting && (
        <DeleteServiceModal
          service={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            setViewingTools((open) => (open?.id === deleting.id ? null : open));
            setDeleting(null);
            load();
          }}
        />
      )}
    </div>
  );
}
