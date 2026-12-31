"use client";

import type { ExecutionEnvironmentResponse } from "@collhive/types";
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
import { countLabel } from "@/lib/executionEnvironments";
import { DisableToolModal } from "../_components/DisableToolModal";
import { ImportDefinitionPanel } from "../_components/ImportDefinitionPanel";
import { RowToggleRefusal } from "../_components/RowToggleRefusal";
import { RunnerFilterNote } from "../_components/RunnerFilterNote";
import { StartFromDefinitionPanel } from "../_components/StartFromDefinitionPanel";
import { useRowEnabledToggle } from "../_components/useRowEnabledToggle";
import { DeleteEnvironmentModal } from "./_components/DeleteEnvironmentModal";
import { EnvironmentStatusBadges } from "./_components/EnvironmentStatusBadges";

const NEW_ROUTE = "/admin/tools/environments/new";
const SANDBOXES_ROUTE = "/admin/tools/environments/sandboxes";

/**
 * The admin Environments page: every execution
 * environment, with its base image, package and tool counts, whether it
 * is enabled, and its image and test badges. Each row links to its
 * edit page; the row menu edits, views its tools (the shared View tools panel) or deletes (a `ConfirmModal`, which shows
 * a 409's blockers inline). An
 * environment is also an MCP server (`kind: "environment"`), which is how
 * personas attach it and security profiles name it.
 */
export function EnvironmentsPageInner() {
  const client = useClient();
  const router = useRouter();
  // ?start=<source id>:<definition id> (the Definitions panel of a source) opens
  // Start from a definition on that definition.
  const params = useSearchParams();
  const start = parseStartParam(params.get("start"));
  // ?runner=<id> (System -> Sandbox runners' "In use" links) shows only the records on it.
  const runnerFilter = params.get("runner");
  const [environments, setEnvironments] = useState<ExecutionEnvironmentResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [viewingTools, setViewingTools] = useState<ExecutionEnvironmentResponse | null>(null);
  const [deleting, setDeleting] = useState<ExecutionEnvironmentResponse | null>(null);
  const [importing, setImporting] = useState(false);
  const [starting, setStarting] = useState(start !== null);

  const load = useCallback(async () => {
    try {
      setEnvironments(await client.admin.listExecutionEnvironments());
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load environments"));
    }
  }, [client]);

  useEffect(() => {
    load().finally(() => setLoading(false));
  }, [load]);

  useAgentNavigateReload(load);

  // Enable / Disable save through the same PATCH the edit page's Enabled switch uses.
  const toggle = useRowEnabledToggle<ExecutionEnvironmentResponse>({
    rows: environments,
    apply: (env, enabled) => client.admin.patchExecutionEnvironment(env.id, { enabled }),
    onChanged: (updated) => {
      setEnvironments((prev) => prev.map((e) => (e.id === updated.id ? updated : e)));
      load();
    },
  });

  // The panel is an extra row under its environment (`renderBelowRow`), so
  // the row's menu trigger stays in the DOM and takes focus back on close.
  function closeTools() {
    const prev = viewingTools;
    setViewingTools(null);
    if (prev) document.getElementById(rowMenuTriggerId(prev.id))?.focus();
  }

  function renderBelowRow(env: ExecutionEnvironmentResponse) {
    const refusal = toggle.refusals[env.id];
    // An environment is an MCP server (same id): its synthesised manifest.
    const panel =
      viewingTools?.id === env.id ? (
        <McpServerToolsPanel
          key={env.id}
          server={{ id: env.id, display_name: env.display_name, kind: "environment" }}
          onClose={closeTools}
        />
      ) : null;
    if (!refusal && !panel) return null;
    return (
      <>
        {refusal && (
          <RowToggleRefusal
            id={env.id}
            refusal={refusal}
            // A refusal that names a code is about its definition: the edit page fixes it.
            link={
              refusal.code
                ? { href: `/admin/tools/environments/${env.id}`, label: "Open the environment" }
                : null
            }
            onDismiss={() => toggle.dismissRefusal(env.id)}
          />
        )}
        {panel}
      </>
    );
  }

  const shown = runnerFilter
    ? environments.filter((env) => env.runner?.id === runnerFilter)
    : environments;
  const filterName =
    environments.find((env) => env.runner?.id === runnerFilter)?.runner?.display_name ??
    "that runner";

  const columns: DataTableColumn<ExecutionEnvironmentResponse>[] = [
    {
      key: "environment",
      header: "Environment",
      render: (env) => (
        <div className="flex flex-col py-1">
          <Link
            href={`/admin/tools/environments/${env.id}`}
            data-agent-id={`environment-link-${env.id}`}
            className="hover:underline"
            style={{ color: "var(--color-text-primary)" }}
          >
            {env.display_name}
          </Link>
        </div>
      ),
    },
    {
      key: "image",
      header: "Base image",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (env) => env.base_image,
    },
    {
      key: "packages",
      header: "Packages",
      render: (env) => (
        <span className="whitespace-nowrap">
          {countLabel(env.packages.length, "package", "packages")}
        </span>
      ),
    },
    {
      key: "tools",
      header: "Tools",
      render: (env) => (
        <span className="whitespace-nowrap">{countLabel(env.tools.length, "tool", "tools")}</span>
      ),
    },
    {
      key: "status",
      header: "Status",
      render: (env) => (
        <div className="flex flex-wrap items-center gap-1 py-1">
          <Pill variant={env.enabled ? "success" : "error"}>
            {env.enabled ? "Enabled" : "Disabled"}
          </Pill>
          <EnvironmentStatusBadges imageStatus={env.image_status} testStatus={env.test_status} />
          {env.needs_setup && <Pill variant="warn">Needs setup</Pill>}
          {env.running_sessions > 0 && (
            <Link
              href={SANDBOXES_ROUTE}
              className="whitespace-nowrap text-xs hover:underline"
              data-testid="environment-running-count"
              style={{ color: "var(--color-text-muted)" }}
            >
              {env.running_sessions} running
            </Link>
          )}
        </div>
      ),
    },
  ];

  function rowMenuItemsFor(env: ExecutionEnvironmentResponse): RowMenuItem[] {
    return [
      {
        label: "Edit",
        dataAgentId: `btn-edit-environment-${env.id}`,
        onSelect: () => router.push(`/admin/tools/environments/${env.id}`),
      },
      {
        label: "View tools",
        dataAgentId: `btn-view-tools-${env.id}`,
        onSelect: () => setViewingTools(env),
      },
      env.enabled
        ? {
            label: "Disable",
            dataAgentId: `btn-disable-environment-${env.id}`,
            disabled: toggle.isBusy(env.id),
            separatorBefore: true,
            onSelect: () => toggle.askDisable(env),
          }
        : {
            label: "Enable",
            dataAgentId: `btn-enable-environment-${env.id}`,
            disabled: toggle.isBusy(env.id),
            separatorBefore: true,
            onSelect: () => {
              toggle.enable(env);
            },
          },
      {
        label: "Delete",
        dataAgentId: `btn-delete-environment-${env.id}`,
        danger: true,
        onSelect: () => setDeleting(env),
      },
    ];
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Environments"
        description={
          <>
            Sandboxes that run a persona's tools in a container for the length of a conversation.
            Attach one to a persona like an MCP server.
          </>
        }
        actions={
          <div className="flex items-center gap-2">
            <Btn
              variant="secondary"
              data-agent-id="btn-running-sandboxes"
              onClick={() => router.push(SANDBOXES_ROUTE)}
            >
              Running sandboxes
            </Btn>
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
              data-agent-id="btn-new-environment"
              icon={<Plus size={13} />}
              onClick={() => router.push(NEW_ROUTE)}
            >
              New environment
            </Btn>
          </div>
        }
      />

      {starting && (
        <StartFromDefinitionPanel
          kind="workspace"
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
        <RunnerFilterNote
          kind="environments"
          runnerName={filterName}
          allHref="/admin/tools/environments"
        />
      )}

      <DataTable
        aria-label="Environments"
        columns={columns}
        rows={shown}
        getRowId={(env) => env.id}
        rowMenu={rowMenuItemsFor}
        renderBelowRow={renderBelowRow}
        rowMenuLabel={(env) => `Actions for ${env.display_name}`}
        page={1}
        pageSize={Math.max(shown.length, 1)}
        totalCount={shown.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage="No environments yet. An environment gives a persona tools that run in a sandbox."
        emptyAction={{ label: "New environment", onClick: () => router.push(NEW_ROUTE) }}
      />

      {toggle.disabling && (
        <DisableToolModal
          name={toggle.disabling.display_name}
          onCancel={toggle.cancelDisable}
          onConfirm={toggle.confirmDisable}
        />
      )}

      {deleting && (
        <DeleteEnvironmentModal
          environment={deleting}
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
