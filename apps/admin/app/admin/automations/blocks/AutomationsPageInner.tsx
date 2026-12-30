"use client";

import type { BlockResponse } from "@collhive/types";
import { Plus } from "lucide-react";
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
import { DeleteBlockModal } from "./_components/DeleteBlockModal";

function isAiStep(block: BlockResponse): boolean {
  return block.kind === "action" && block.subtype === "ai_step";
}

function usedInText(block: BlockResponse): string {
  const n = block.used_in ?? 0;
  return `${n} automation${n === 1 ? "" : "s"}`;
}

// Human label, not the raw enum string — "for_each" reads "For Each".
function kindLabel(kind: string): string {
  return kind
    .split("_")
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

/**
 * The Blocks tab: the library as a `DataTable` (migrated
 * off the earlier master-detail rail+inline-panel shape), with columns
 * Block/Kind/Status/Used in. Create/edit graduated to their own routes
 * (`/admin/automations/blocks/new`, `/admin/automations/blocks/{id}/edit`
 * — see those `*PageInner.tsx` files, both built on the unchanged
 * `BlockForm`). `DeleteBlockModal`'s `ConfirmModal` confirm is unchanged —
 * "confirmations stay modal".
 */
export function AutomationsPageInner() {
  const client = useClient();
  const router = useRouter();

  const [blocks, setBlocks] = useState<BlockResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [deletingBlock, setDeletingBlock] = useState<BlockResponse | null>(null);

  const load = useCallback(async () => {
    const list = await client.admin.listAutomationBlocks();
    setBlocks(list);
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  // The assistant's create-block flow navigates here on success; when we are
  // ALREADY on this route that navigation is a no-op, so reload on the
  // broadcast instead (see hooks/useAgentNavigateReload.ts).
  useAgentNavigateReload(load);

  function handleDeleted() {
    if (!deletingBlock) return;
    setBlocks((prev) => prev.filter((b) => b.id !== deletingBlock.id));
    setDeletingBlock(null);
  }

  const columns: DataTableColumn<BlockResponse>[] = [
    {
      key: "block",
      header: "Block",
      render: (b) => (
        // The bare `data-agent-id={b.id}` (the admin-agent focus
        // target for automation_blocks_write) lives HERE, not relying on
        // DataTable's own row-level `data-agent-id` (from `getRowId`) —
        // that element carries no `tabIndex`, so `el.focus()` (`domFocus`
        // in `useAgentActions.ts`) is a silent no-op on it. `getRowId`
        // below returns a DIFFERENT, prefixed string for exactly this
        // reason, so this is the only element matching the bare-id
        // selector, and `tabIndex={-1}` makes it a valid, non-tab-order
        // focus target — mirroring the retired `BlockRow.tsx`'s own
        // comment on this exact mechanism. DataTable itself is a shared
        // primitive out of this file's scope to change. If every DataTable
        // row that carries a `data-agent-id` took `tabIndex={-1}`, this
        // file's `getRowId` could go back to the bare id and this
        // workaround could be deleted; switching to the bare id without
        // that would collide with DataTable's own row
        // `data-agent-id` and BREAK focus_element today, since
        // `document.querySelector` returns the first (non-focusable) match
        // in document order — see UX.md for the fuller note).
        <button
          type="button"
          data-agent-id={b.id}
          tabIndex={-1}
          onClick={() => router.push(`/admin/automations/blocks/${b.id}/edit`)}
          className="flex flex-col py-1 text-left"
        >
          <span className="flex items-center gap-2">
            <span style={{ color: "var(--color-text-primary)" }}>{b.display_name}</span>
            {isAiStep(b) && (
              <span
                className="shrink-0 px-1.5 py-0.5 font-mono text-[9px]"
                style={{ color: "var(--color-success)", background: "var(--pill-wash-success)" }}
              >
                read-only
              </span>
            )}
          </span>
          {b.description && (
            <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              {b.description}
            </span>
          )}
        </button>
      ),
    },
    {
      key: "kind",
      header: "Kind",
      render: (b) => <Pill variant="muted">{kindLabel(b.kind)}</Pill>,
    },
    {
      key: "status",
      header: "Status",
      render: (b) => (
        <Pill variant={b.enabled ? "success" : "muted"}>{b.enabled ? "enabled" : "disabled"}</Pill>
      ),
    },
    {
      key: "used_in",
      header: "Used in",
      render: (b) => <Pill variant="muted">{usedInText(b)}</Pill>,
    },
  ];

  function rowMenuItemsFor(b: BlockResponse): RowMenuItem[] {
    return [
      {
        label: "Delete",
        dataAgentId: `btn-delete-block-${b.id}`,
        danger: true,
        onSelect: () => setDeletingBlock(b),
      },
    ];
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Blocks"
        description="Reusable building blocks — triggers, conditions, actions, deliveries and loops — composed into automations."
        actions={
          <Btn
            data-agent-id="btn-add-block"
            icon={<Plus size={13} />}
            onClick={() => router.push("/admin/automations/blocks/new")}
          >
            New block
          </Btn>
        }
      />

      <DataTable
        aria-label="Blocks"
        columns={columns}
        rows={blocks}
        getRowId={(b) => `block-${b.id}`}
        page={1}
        pageSize={Math.max(blocks.length, 1)}
        totalCount={blocks.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage="No blocks registered."
        rowMenuLabel={(b) => `Actions for ${b.display_name}`}
        rowMenu={rowMenuItemsFor}
      />

      {deletingBlock && (
        <DeleteBlockModal
          block={deletingBlock}
          onClose={() => setDeletingBlock(null)}
          onDeleted={handleDeleted}
        />
      )}
    </div>
  );
}
