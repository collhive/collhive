"use client";

import type { ServiceResponse, ServiceRevisionSummary } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill, type PillVariant } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { jobOutcome } from "@/lib/environmentJobs";
import { isRollback, versionLabel } from "@/lib/services";
import { DefinitionOrigin } from "../../_components/DefinitionOrigin";
import { ServiceVersionDetails } from "./ServiceVersionDetails";

const STATUS_VARIANT: Record<ServiceRevisionSummary["status"], PillVariant> = {
  queued: "muted",
  running: "accent-outline",
  succeeded: "success",
  failed: "error",
};

/**
 * The Versions tab: every saved version, newest first, with its state, when
 * it was made and a short hash of its code. Per version: **View changes**
 * (the diff against the earlier version with different code), **Publish** (a
 * newer succeeded version) or **Roll back to this version** (an older one) -
 * both through the page's one confirm - **Load into editor** (the version's
 * code becomes the Code tab's unsaved text) and **Try**. A failed version
 * shows its error under its row.
 */
export function ServiceVersionsTab({
  service,
  onPublish,
  onLoadIntoEditor,
  onTry,
}: {
  service: ServiceResponse;
  onPublish: (revision: ServiceRevisionSummary) => void;
  onLoadIntoEditor: (source: string, revision: ServiceRevisionSummary) => void;
  onTry: (revision: ServiceRevisionSummary) => void;
}) {
  const client = useClient();
  const [revisions, setRevisions] = useState<ServiceRevisionSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [diffOpen, setDiffOpen] = useState<ReadonlySet<string>>(new Set());
  const [loadingSource, setLoadingSource] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const list = await client.admin.listServiceRevisions(service.id);
      setRevisions([...list].sort((a, b) => b.number - a.number));
      setError(null);
    } catch (e) {
      setError(apiErrorText(e, "Failed to load the versions"));
    }
  }, [client, service.id]);

  // A new version, a version finishing and a publish all change the list.
  // biome-ignore lint/correctness/useExhaustiveDependencies: reload on these identities
  useEffect(() => {
    load().catch(() => {});
  }, [
    load,
    service.latest_revision?.id,
    service.latest_revision?.status,
    service.published_revision?.id,
  ]);

  function toggleDiff(id: string) {
    setDiffOpen((open) => {
      const next = new Set(open);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  }

  async function loadIntoEditor(revision: ServiceRevisionSummary) {
    setLoadingSource(revision.id);
    try {
      const full = await client.admin.getServiceRevision(service.id, revision.id);
      onLoadIntoEditor(full.source, revision);
    } catch (e) {
      setError(apiErrorText(e, "Failed to load that version's code"));
    } finally {
      setLoadingSource(null);
    }
  }

  const columns: DataTableColumn<ServiceRevisionSummary>[] = [
    {
      key: "version",
      header: "Version",
      className: "font-mono text-xs",
      render: (r) => versionLabel(r.number),
    },
    {
      key: "status",
      header: "Status",
      render: (r) => (
        <span className="flex flex-wrap items-center gap-1 py-1">
          <Pill variant={STATUS_VARIANT[r.status] ?? jobOutcome(r.status).variant}>
            {jobOutcome(r.status).label}
          </Pill>
          {service.published_revision?.id === r.id && (
            <Pill variant="accent-outline">Published</Pill>
          )}
          {r.published_at && (
            <span
              className="text-xs"
              style={{ color: "var(--color-text-muted)" }}
              title={new Date(r.published_at).toLocaleString()}
            >
              {r.published_automatically
                ? "Published by CollHive (automatic image update)"
                : r.published_by_name
                  ? `Published by ${r.published_by_name}`
                  : "Published"}
            </span>
          )}
        </span>
      ),
    },
    {
      key: "created",
      header: "Created",
      render: (r) => (
        <span className="flex flex-col py-1">
          <span className="whitespace-nowrap" title={new Date(r.created_at).toLocaleString()}>
            {relativeTime(r.created_at)}
          </span>
          {service.imported_from?.service_revision_id === r.id && (
            <DefinitionOrigin origin={service.imported_from} compact />
          )}
        </span>
      ),
    },
    {
      key: "hash",
      header: "Code hash",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (r) => r.source_hash.slice(0, 12),
    },
    {
      key: "actions",
      header: "",
      width: "420px",
      render: (r) => {
        const published = service.published_revision?.id === r.id;
        const canPublish = r.status === "succeeded" && !published;
        const rollback = isRollback(service, r);
        const n = r.number;
        return (
          <div className="flex flex-wrap gap-2 py-1">
            <Btn
              size="sm"
              variant="ghost"
              data-agent-id={`btn-version-changes-${n}`}
              aria-label={`View changes in version ${n}`}
              aria-expanded={diffOpen.has(r.id)}
              onClick={() => toggleDiff(r.id)}
            >
              View changes
            </Btn>
            {canPublish && (
              <Btn
                size="sm"
                variant={rollback ? "secondary" : "primary"}
                data-agent-id={`btn-version-publish-${n}`}
                aria-label={rollback ? `Roll back to version ${n}` : `Publish version ${n}`}
                onClick={() => onPublish(r)}
              >
                {rollback ? "Roll back to this version" : "Publish"}
              </Btn>
            )}
            <Btn
              size="sm"
              variant="ghost"
              data-agent-id={`btn-version-load-${n}`}
              aria-label={`Load version ${n} into the editor`}
              disabled={loadingSource === r.id}
              onClick={() => {
                loadIntoEditor(r).catch(() => {});
              }}
            >
              Load into editor
            </Btn>
            {r.status === "succeeded" && (
              <Btn
                size="sm"
                variant="ghost"
                data-agent-id={`btn-version-try-${n}`}
                aria-label={`Try version ${n}`}
                onClick={() => onTry(r)}
              >
                Try
              </Btn>
            )}
          </div>
        );
      },
    },
  ];

  return (
    <div className="flex flex-col gap-3">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Every save of the code or the packages is a version. Employees call the published one until
        you publish another; publishing an older version rolls back.
      </p>
      {error && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <DataTable
        aria-label="Versions"
        columns={columns}
        rows={revisions ?? []}
        getRowId={(r) => r.id}
        renderBelowRow={(r) =>
          diffOpen.has(r.id) || r.status === "failed" ? (
            <ServiceVersionDetails
              serviceId={service.id}
              revision={r}
              showDiff={diffOpen.has(r.id)}
            />
          ) : null
        }
        page={1}
        pageSize={Math.max(revisions?.length ?? 0, 1)}
        totalCount={revisions?.length ?? 0}
        onPageChange={() => {}}
        hideFooter
        loading={revisions === null && error === null}
        emptyMessage="No versions yet."
      />
    </div>
  );
}
