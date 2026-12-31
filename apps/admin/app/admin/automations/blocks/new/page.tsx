"use client";

import type { BlockResponse } from "@collhive/types";
import { useRouter } from "next/navigation";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { BlockBreadcrumb } from "../_components/BlockBreadcrumb";
import { BlockForm } from "../_components/BlockForm";

/**
 * `/admin/automations/blocks/new` (migrated off the earlier
 * master-detail rail's inline "new" panel). `BlockForm` is unchanged — it
 * already owned nothing but the form body; this route supplies the page
 * chrome (breadcrumb, title) the old rail used to own.
 */
export default function BlockNewPage() {
  const router = useRouter();

  function goToList() {
    router.push("/admin/automations/blocks");
  }

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <div className="mb-6">
        <BlockBreadcrumb current="New block" />
        <PageHeader title="New block" />
      </div>
      <div className="w-full max-w-xl">
        <BlockForm
          block={null}
          onSaved={(saved: BlockResponse) =>
            router.push(`/admin/automations/blocks/${saved.id}/edit`)
          }
          onCancel={goToList}
        />
      </div>
    </div>
  );
}
