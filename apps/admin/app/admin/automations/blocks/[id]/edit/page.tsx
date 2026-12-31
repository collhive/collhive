"use client";

import type { BlockResponse } from "@collhive/types";
import { Loader2, Trash2 } from "lucide-react";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useClient } from "@/lib/client";
import { BlockBreadcrumb } from "../../_components/BlockBreadcrumb";
import { BlockForm } from "../../_components/BlockForm";
import { DeleteBlockModal } from "../../_components/DeleteBlockModal";

/**
 * `/admin/automations/blocks/{id}/edit` (migrated off the
 * earlier master-detail rail's inline "edit" panel). This route supplies
 * the page chrome (breadcrumb, title, Delete button) the old rail used to
 * own; `DeleteBlockModal`'s `ConfirmModal` confirm is unchanged. `BlockForm`
 * uses `StickySaveBar` with derived `dirty` — its Cancel/Save
 * are now both disabled until something changes, same as every other
 * edit-mode `StickySaveBar` page (System/Models/Branding).
 */
export default function BlockEditPage() {
  const client = useClient();
  const router = useRouter();
  const params = useParams<{ id: string }>();
  const blockId = params.id;

  const [block, setBlock] = useState<BlockResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const load = useCallback(async () => {
    const list = await client.admin.listAutomationBlocks();
    const found = list.find((b) => b.id === blockId) ?? null;
    setBlock(found);
    setNotFound(found === null);
  }, [client, blockId]);

  useEffect(() => {
    load()
      .catch(() => setNotFound(true))
      .finally(() => setLoading(false));
  }, [load]);

  function goToList() {
    router.push("/admin/automations/blocks");
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  if (notFound || !block) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8">
        <p style={{ color: "var(--color-text-muted)" }}>This block could not be found.</p>
      </div>
    );
  }

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <div className="mb-6">
        <BlockBreadcrumb current={block.display_name} />
        <PageHeader
          title={block.display_name}
          description={block.description}
          actions={
            <button
              type="button"
              data-agent-id={`btn-delete-block-detail-${block.id}`}
              onClick={() => setDeleting(true)}
              className="flex shrink-0 items-center gap-1.5 border px-3.5 py-2 text-xs font-semibold uppercase tracking-wider"
              style={{
                border: "1px solid color-mix(in srgb, var(--color-error) 40%, transparent)",
                color: "var(--color-error)",
              }}
            >
              <Trash2 size={13} /> Delete
            </button>
          }
        />
      </div>
      <div className="w-full max-w-xl">
        <BlockForm key={block.id} block={block} onSaved={setBlock} onCancel={goToList} />
      </div>

      {deleting && (
        <DeleteBlockModal block={block} onClose={() => setDeleting(false)} onDeleted={goToList} />
      )}
    </div>
  );
}
