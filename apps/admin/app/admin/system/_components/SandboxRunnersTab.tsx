"use client";

import type {
  ImplicitSandboxRunner,
  SandboxRunnerConflict,
  SandboxRunnerResponse,
} from "@collhive/types";
import { Loader2, Plus } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { DataTable, type DataTableColumn } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { gpuCountText } from "@/lib/sandboxGpus";
import { inUseText, runnerConflictOf, runnerHealth } from "@/lib/sandboxRunners";
import { runnerSizeLines } from "@/lib/sandboxSizes";
import { SandboxRunnerConflictNotice } from "./SandboxRunnerConflictNotice";
import { SandboxRunnerDeleteConfirm } from "./SandboxRunnerDeleteConfirm";
import { SandboxRunnerPanel } from "./SandboxRunnerPanel";

const DEFAULT_REASON = "Make another runner the default first.";

/**
 * Admin -> System -> Sandbox runners: the machines that run environments and
 * services in containers. Add and edit are an inline panel; Delete is confirmed in place; a
 * disable or delete of a runner in use is refused by the server and the refusal names the
 * records. While no runner exists and the in-process dev runner is on, that runner is shown
 * read-only.
 */
export function SandboxRunnersTab({ openRunnerId = null }: { openRunnerId?: string | null } = {}) {
  const client = useClient();
  const [runners, setRunners] = useState<SandboxRunnerResponse[] | null>(null);
  const [implicit, setImplicit] = useState<ImplicitSandboxRunner | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<SandboxRunnerResponse | "new" | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [checking, setChecking] = useState<string | null>(null);
  const [rowError, setRowError] = useState<string | null>(null);
  const [rowConflict, setRowConflict] = useState<SandboxRunnerConflict | null>(null);

  const load = useCallback(async () => {
    try {
      const out = await client.admin.listSandboxRunners();
      setRunners(out.runners);
      setImplicit(out.implicit_default ?? null);
      setLoadError(null);
    } catch (e) {
      setLoadError(definitionErrorText(e, "The runners could not be loaded."));
    }
  }, [client]);

  useEffect(() => {
    void load();
  }, [load]);

  // `&runner=<id>` in the address opens that runner's edit panel once the list is in, once;
  // an id that is no runner leaves just the list.
  const opened = useRef(false);
  useEffect(() => {
    if (opened.current || !openRunnerId || runners === null) return;
    opened.current = true;
    const runner = runners.find((r) => r.id === openRunnerId);
    if (runner) setEditing(runner);
  }, [openRunnerId, runners]);

  function replace(saved: SandboxRunnerResponse) {
    setRunners((list) => {
      // The default is one runner: a new one takes the mark from the others.
      const rest = (list ?? [])
        .filter((r) => r.id !== saved.id)
        .map((r) => (saved.is_default ? { ...r, is_default: false } : r));
      return [...rest, saved].sort((a, b) =>
        a.display_name.toLowerCase().localeCompare(b.display_name.toLowerCase())
      );
    });
  }

  async function run(id: string, action: () => Promise<SandboxRunnerResponse>) {
    setBusy(id);
    setRowError(null);
    setRowConflict(null);
    try {
      const updated = await action();
      replace(updated);
      // A first runner replaces the dev runner; a new default moves the counts.
      setImplicit(null);
      if (updated.is_default) void load();
    } catch (e) {
      const conflict = runnerConflictOf(e);
      if (conflict) setRowConflict(conflict);
      else setRowError(definitionErrorText(e, "That did not work."));
    } finally {
      setBusy(null);
    }
  }

  if (runners === null && !loadError) {
    return (
      <div className="flex items-center justify-center p-8" role="status">
        <Loader2 size={20} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  const list = runners ?? [];
  const others = list.length > 1;
  const columns: DataTableColumn<SandboxRunnerResponse>[] = [
    {
      key: "name",
      header: "Name",
      render: (r) => {
        // A dedicated runner is marked, with how many GPUs it reports and how many
        // are free (as of its last check).
        const gpuCount = r.dedicated ? gpuCountText(r.gpus ?? []) : null;
        return (
          <span className="flex flex-col gap-0.5">
            <span className="flex items-center gap-2 font-semibold">
              {r.display_name}
              {r.is_default && <Pill variant="accent-outline">Default</Pill>}
              {r.dedicated && <Pill variant="warn">GPU</Pill>}
            </span>
            {gpuCount && (
              <span
                className="text-xs font-normal"
                data-testid={`runner-gpu-count-${r.id}`}
                style={{ color: "var(--color-text-muted)" }}
              >
                {gpuCount}
              </span>
            )}
          </span>
        );
      },
    },
    {
      key: "address",
      header: "Address",
      className: "font-mono text-xs",
      render: (r) => r.base_url,
    },
    {
      key: "enabled",
      header: "State",
      render: (r) => (
        <Pill variant={r.enabled ? "success" : "muted"}>{r.enabled ? "Enabled" : "Disabled"}</Pill>
      ),
    },
    {
      key: "health",
      header: "Health",
      render: (r) => {
        if (checking === r.id) return <span className="text-xs">Checking…</span>;
        const h = runnerHealth(r);
        return (
          <span
            className="text-xs"
            title={h.title}
            style={{
              color: h.ok === false ? "var(--color-error)" : "var(--color-text-secondary)",
            }}
          >
            {h.text}
          </span>
        );
      },
    },
    {
      key: "size",
      header: "Size",
      className: "text-xs",
      render: (r) => {
        const [now, max] = runnerSizeLines(r);
        return (
          <span className="flex flex-col">
            <span className="whitespace-nowrap">{now}</span>
            <span className="whitespace-nowrap" style={{ color: "var(--color-text-muted)" }}>
              {max}
            </span>
          </span>
        );
      },
    },
    {
      key: "use",
      header: "In use",
      render: (r) => (
        <span className="text-xs">
          {r.in_use.environments === 0 && r.in_use.services === 0 ? (
            inUseText(r.in_use)
          ) : (
            <>
              {r.in_use.environments > 0 && (
                <Link href={`/admin/tools/environments?runner=${r.id}`} className="underline">
                  {inUseText({ environments: r.in_use.environments, services: 0 })}
                </Link>
              )}
              {r.in_use.environments > 0 && r.in_use.services > 0 && ", "}
              {r.in_use.services > 0 && (
                <Link href={`/admin/tools/services?runner=${r.id}`} className="underline">
                  {inUseText({ environments: 0, services: r.in_use.services })}
                </Link>
              )}
            </>
          )}
        </span>
      ),
    },
    {
      key: "token",
      header: "Token",
      render: (r) => (r.has_token ? <Pill variant="muted">Token set</Pill> : null),
    },
  ];

  return (
    <div className="flex flex-col gap-4" data-testid="sandbox-runners-tab">
      <div className="flex items-center gap-3">
        <p className="max-w-2xl text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          A sandbox runner is a machine that runs environments and services in containers. Each
          environment and service chooses one; new ones use the default.
        </p>
        <span className="ml-auto">
          <Btn
            data-agent-id="btn-add-sandbox-runner"
            icon={<Plus size={13} />}
            onClick={() => setEditing("new")}
          >
            Add runner
          </Btn>
        </span>
      </div>

      {editing && (
        <SandboxRunnerPanel
          key={editing === "new" ? "new" : editing.id}
          runner={editing === "new" ? null : editing}
          onClose={() => {
            setEditing(null);
            // A deep link's `&runner=` would reopen the panel on a reload: drop it.
            if (window.location.search.includes("runner=")) {
              window.history.replaceState(
                null,
                "",
                `${window.location.pathname}?tab=sandbox-runners`
              );
            }
          }}
          onSaved={(saved) => {
            replace(saved);
            setImplicit(null);
          }}
        />
      )}

      {loadError && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      )}
      {rowError && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {rowError}
        </p>
      )}
      {rowConflict && <SandboxRunnerConflictNotice conflict={rowConflict} />}

      {implicit && (
        <div
          className="flex flex-col gap-1 p-4 text-[13px]"
          data-testid="implicit-sandbox-runner"
          style={{ border: "1px solid var(--color-border-dark)" }}
        >
          <span className="flex items-center gap-2 font-semibold">
            {implicit.display_name}
            <Pill variant="accent-outline">Default</Pill>
          </span>
          <span className="font-mono text-xs" style={{ color: "var(--color-text-secondary)" }}>
            {implicit.base_url}
          </span>
          <span style={{ color: "var(--color-text-muted)" }}>Add a runner to replace it.</span>
        </div>
      )}

      {list.length > 0 && (
        <DataTable
          aria-label="Sandbox runners"
          columns={columns}
          rows={list}
          getRowId={(r) => r.id}
          page={1}
          pageSize={Math.max(list.length, 1)}
          totalCount={list.length}
          onPageChange={() => {}}
          hideFooter
          rowMenuLabel={(r) => `Actions for ${r.display_name}`}
          rowMenu={(r) => [
            {
              label: "Check now",
              onSelect: () => {
                setChecking(r.id);
                void run(r.id, () => client.admin.checkSandboxRunner(r.id)).finally(() =>
                  setChecking(null)
                );
              },
              disabled: busy === r.id,
            },
            { label: "Edit", onSelect: () => setEditing(r) },
            {
              label: "Make default",
              onSelect: () => void run(r.id, () => client.admin.makeSandboxRunnerDefault(r.id)),
              disabled: r.is_default || !r.enabled,
              disabledReason: r.is_default ? "This is already the default." : "Enable it first.",
            },
            {
              label: r.enabled ? "Disable" : "Enable",
              onSelect: () =>
                void run(r.id, () =>
                  client.admin.updateSandboxRunner(r.id, { enabled: !r.enabled })
                ),
              disabled: r.enabled && r.is_default,
              disabledReason: DEFAULT_REASON,
            },
            {
              label: "Delete",
              danger: true,
              separatorBefore: true,
              onSelect: () => setDeleting(r.id),
              disabled: r.is_default && others,
              disabledReason: DEFAULT_REASON,
            },
          ]}
          renderBelowRow={(r) =>
            deleting === r.id ? (
              <SandboxRunnerDeleteConfirm
                runner={r}
                onCancel={() => setDeleting(null)}
                onDeleted={() => {
                  setDeleting(null);
                  setRunners((rows) => (rows ?? []).filter((x) => x.id !== r.id));
                  // The last runner gone: the dev runner may be the default again.
                  if (list.length === 1) void load();
                }}
              />
            ) : null
          }
        />
      )}
    </div>
  );
}
