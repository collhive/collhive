"use client";

import type { BlueprintAdminListItem } from "@collhive/types";
import { AlertTriangle, Loader2, Plus } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import type { RowMenuItem } from "@/app/admin/_components/RowMenu";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { DeleteBlueprintModal } from "./_components/DeleteBlueprintModal";
import { PersonaSkillReadinessBand } from "./_components/PersonaSkillReadinessBand";
import { RenameBlueprintBand } from "./_components/RenameBlueprintBand";
import { blueprintErrorLines } from "./_lib/blueprintErrors";

/**
 * The admin blueprint library (migrated onto the shared
 * primitives): columns Blueprint/Instances/Personas/Status, Publish/
 * Unpublish inline on the row, a kebab `RowMenu` for Edit (the name-click's route), Rename and Delete.
 * `NewBlueprintModal` (a one-field form dialog) → route page
 * `/admin/automations/workflows/new`. `DeleteBlueprintModal`'s
 * `ConfirmModal` confirm is unchanged. Clicking a row opens the shared
 * graph composer at its own route (`./[id]`) — a full page, not an
 * inline panel — unchanged, out of scope.
 */
export function WorkflowsPageInner() {
  const client = useClient();
  const router = useRouter();

  const [blueprints, setBlueprints] = useState<BlueprintAdminListItem[]>([]);
  const [loading, setLoading] = useState(true);
  // blueprint_id -> attached persona names. The admin blueprint list/detail
  // carries no persona linkage of its own (`BlueprintAdminListItem`/
  // `BlueprintAdminDetail` — neither has a `persona_ids` field, unlike the
  // employee-facing `BlueprintOut`), so this is built by walking every
  // persona that reports at least one attached automation
  // (`PersonaListItem.automation_count`) and reading its real attachment
  // list (`PersonaResponse.automations`) — an admin-catalog-sized N+1
  // (small N in practice), not a hot path.
  const [personaNamesByBlueprint, setPersonaNamesByBlueprint] = useState<Map<string, string[]>>(
    new Map()
  );
  const [publishing, setPublishing] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<BlueprintAdminListItem | null>(null);
  const [renaming, setRenaming] = useState<BlueprintAdminListItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  // a failed list fetch used to be
  // indistinguishable from a genuinely empty catalog (`load().catch(() =>
  // {})` swallowed everything) — an API outage rendered the exact same
  // "No blueprints yet" empty state a brand-new deployment would. Tracked
  // separately from `error` (the publish/unpublish action's own inline
  // message, unrelated to whether the list itself loaded).
  const [loadFailed, setLoadFailed] = useState(false);

  const load = useCallback(async () => {
    const list = await client.admin.listBlueprints();
    setBlueprints(list);

    const personas = await client.admin.listPersonas();
    const withAutomations = personas.filter((p) => p.automation_count > 0);
    const details = await Promise.all(
      withAutomations.map((p) => client.admin.getPersona(p.id).catch(() => null))
    );
    const map = new Map<string, string[]>();
    for (const detail of details) {
      if (!detail) continue;
      for (const automation of detail.automations) {
        map.set(automation.id, [...(map.get(automation.id) ?? []), detail.name]);
      }
    }
    setPersonaNamesByBlueprint(map);
  }, [client]);

  const loadOrShowError = useCallback(async () => {
    setLoadFailed(false);
    try {
      await load();
    } catch {
      setLoadFailed(true);
    }
  }, [load]);

  useEffect(() => {
    loadOrShowError().finally(() => setLoading(false));
  }, [loadOrShowError]);

  useAgentNavigateReload(loadOrShowError);

  function handleOpen(id: string) {
    router.push(`/admin/automations/workflows/${id}`);
  }

  async function handleTogglePublish(blueprint: BlueprintAdminListItem) {
    setPublishing(blueprint.id);
    setError(null);
    try {
      const updated = blueprint.published
        ? await client.admin.unpublishBlueprint(blueprint.id)
        : await client.admin.publishBlueprint(blueprint.id);
      setBlueprints((prev) => prev.map((b) => (b.id === updated.id ? updated : b)));
    } catch (e) {
      setError(blueprintErrorLines(e, "Failed to change publish state").join(" "));
    } finally {
      setPublishing(null);
    }
  }

  function handleRenamed(updated: BlueprintAdminListItem) {
    setBlueprints((prev) => prev.map((b) => (b.id === updated.id ? updated : b)));
    setRenaming(null);
  }

  function handleDeleted() {
    if (!deleting) return;
    setBlueprints((prev) => prev.filter((b) => b.id !== deleting.id));
    setDeleting(null);
  }

  const columns: DataTableColumn<BlueprintAdminListItem>[] = [
    {
      key: "blueprint",
      header: "Blueprint",
      render: (b) => (
        // The bare `data-agent-id={b.id}` (the admin-agent focus
        // target for automation_blueprints_write) lives HERE, not on
        // DataTable's own row `data-agent-id` (from `getRowId`) — that
        // element carries no `tabIndex`, so `.focus()` is a silent no-op
        // on it. `getRowId` below returns a prefixed string for exactly
        // this reason. DataTable is a shared primitive out of this
        // scope to change. If every DataTable row that carries a
        // `data-agent-id` took `tabIndex={-1}`, `getRowId` could go back to
        // the bare id and this workaround could be deleted; switching to
        // the bare id without that would collide with DataTable's own row
        // `data-agent-id` and BREAK focus_element — see UX.md for the
        // fuller note; same pattern as the Blocks/Models pages).
        <div className="flex flex-col gap-1 py-1">
          <button
            type="button"
            data-agent-id={b.id}
            tabIndex={-1}
            onClick={() => handleOpen(b.id)}
            className="text-left"
          >
            <span style={{ color: "var(--color-text-primary)" }}>{b.display_name}</span>
          </button>
          {/* The persona health marker — a
              persona this blueprint is attached to misses a step's skill. */}
          <PersonaSkillReadinessBand compact readiness={b.persona_skill_readiness} />
          {/* Some AI step could call a tool that makes changes - each
              employee who enables it approves those for their own instance. */}
          {b.writes && (
            <span data-testid={`blueprint-writes-badge-${b.id}`}>
              <Pill variant="accent-outline">
                {b.writes_blocked ? "Writes (blocked: read-only workspace)" : "Writes"}
              </Pill>
            </span>
          )}
        </div>
      ),
    },
    {
      key: "instances",
      header: "Instances",
      render: (b) => (
        <Pill variant="muted">
          {b.instance_count} instance{b.instance_count === 1 ? "" : "s"}
        </Pill>
      ),
    },
    {
      key: "personas",
      header: "Personas",
      render: (b) => {
        const names = personaNamesByBlueprint.get(b.id) ?? [];
        if (names.length === 0) return "—";
        return (
          <div className="flex flex-wrap gap-1">
            {names.map((n) => (
              <Pill key={n} variant="accent-outline">
                ✦ {n}
              </Pill>
            ))}
          </div>
        );
      },
    },
    {
      key: "status",
      header: "Status",
      render: (b) => (
        <div className="flex items-center gap-2">
          <Pill variant={b.published ? "success" : "accent-outline"}>
            {b.published ? "Published" : "Unpublished"}
          </Pill>
          <Btn
            variant="ghost"
            size="sm"
            data-agent-id={`btn-toggle-publish-${b.id}`}
            disabled={publishing === b.id}
            onClick={() => void handleTogglePublish(b)}
          >
            {publishing === b.id ? (
              <Loader2 size={12} className="animate-spin" />
            ) : b.published ? (
              "Unpublish"
            ) : (
              "Publish"
            )}
          </Btn>
        </div>
      ),
    },
  ];

  function rowMenuItemsFor(b: BlueprintAdminListItem): RowMenuItem[] {
    return [
      {
        // The same destination as clicking the name.
        label: "Edit",
        dataAgentId: `btn-edit-blueprint-${b.id}`,
        onSelect: () => handleOpen(b.id),
      },
      {
        // Renames it for every employee without a name of their own.
        label: "Rename",
        dataAgentId: `btn-rename-blueprint-${b.id}`,
        onSelect: () => setRenaming(b),
      },
      {
        label: "Delete",
        dataAgentId: `btn-delete-blueprint-${b.id}`,
        danger: true,
        separatorBefore: true,
        onSelect: () => setDeleting(b),
      },
    ];
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Automations"
        description="Admin-authored blueprints — each employee who enables one gets their own instance: their schedule, their tokens, their runs. Unpublishing stops NEW enablement; anyone already enabled keeps running."
        actions={
          <Btn
            data-agent-id="btn-new-blueprint"
            icon={<Plus size={13} />}
            onClick={() => router.push("/admin/automations/workflows/new")}
          >
            New blueprint
          </Btn>
        }
      />

      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      {/* a failed REFRESH
          (e.g. an agent-triggered `useAgentNavigateReload` reload, or a
          manual Retry) must not blank an already-loaded table — `blueprints`
          keeps whatever it last successfully held (`load()` never clears it
          on a later failure), so this inline notice renders ALONGSIDE the
          stale-but-real rows instead of replacing them; the full-page error
          state below is reserved for the case there is truly nothing to
          fall back on. */}
      {loadFailed && blueprints.length > 0 && (
        <div
          role="alert"
          className="flex items-center gap-2 text-xs"
          style={{ color: "var(--color-error)" }}
        >
          <AlertTriangle size={14} />
          <span>Failed to refresh — showing the last loaded list.</span>
          <button
            type="button"
            onClick={() => void loadOrShowError()}
            className="underline"
            style={{ color: "var(--color-accent-text)" }}
          >
            Retry
          </button>
        </div>
      )}

      {renaming && (
        <RenameBlueprintBand
          key={renaming.id}
          blueprint={renaming}
          onCancel={() => setRenaming(null)}
          onRenamed={handleRenamed}
        />
      )}

      {loadFailed && blueprints.length === 0 ? (
        <div
          className="flex flex-col items-center gap-3 p-10 text-center"
          style={{ color: "var(--color-error)", border: "1px solid var(--color-border-dark)" }}
          role="alert"
        >
          <AlertTriangle size={32} />
          <p className="text-sm">Failed to load blueprints.</p>
          <button
            type="button"
            onClick={() => void loadOrShowError()}
            className="text-xs underline"
            style={{ color: "var(--color-accent-text)" }}
          >
            Retry
          </button>
        </div>
      ) : (
        <DataTable
          aria-label="Automations"
          columns={columns}
          rows={blueprints}
          getRowId={(b) => `blueprint-${b.id}`}
          page={1}
          pageSize={Math.max(blueprints.length, 1)}
          totalCount={blueprints.length}
          onPageChange={() => {}}
          hideFooter
          loading={loading}
          emptyMessage="No blueprints yet."
          rowMenuLabel={(b) => `Actions for ${b.display_name}`}
          rowMenu={rowMenuItemsFor}
        />
      )}

      {deleting && (
        <DeleteBlueprintModal
          blueprint={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={handleDeleted}
        />
      )}
    </div>
  );
}
