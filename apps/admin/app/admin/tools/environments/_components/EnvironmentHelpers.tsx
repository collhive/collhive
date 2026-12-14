"use client";

import type { EnvironmentHelperSummary } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { formatBytes, timeLabel } from "@/lib/runningSandboxes";
import { DeleteHelperModal } from "./DeleteHelperModal";
import { HelperCode } from "./HelperCode";

const muted = { color: "var(--color-text-muted)" } as const;

export const NO_HELPERS_MESSAGE = "No helpers saved yet.";
const HELPERS_PAGE_SIZE = 25;

/**
 * The environment page's Helpers section: every
 * user's helper scripts the model saved in this environment, by owner,
 * persona, name, one-line description, size and last use (blank until a
 * session runs it). "View code" shows the helper's code under the table;
 * "Delete" confirms in a `ConfirmModal`. Helpers are private to a user, a
 * persona and an environment; admins see and delete them here.
 */
export function EnvironmentHelpers({
  environmentId,
  reloadSignal = 0,
}: {
  environmentId: string;
  /** Bump to refetch the list (the assistant deleted a helper). */
  reloadSignal?: number;
}) {
  const client = useClient();
  const [helpers, setHelpers] = useState<EnvironmentHelperSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [viewing, setViewing] = useState<EnvironmentHelperSummary | null>(null);
  const [deleting, setDeleting] = useState<EnvironmentHelperSummary | null>(null);
  const [page, setPage] = useState(1);

  const load = useCallback(async () => {
    try {
      const all = await client.admin.listEnvironmentHelpers(environmentId);
      setHelpers(all);
      // A delete can empty the last page: move back to the last one left.
      setPage((p) => Math.min(p, Math.max(1, Math.ceil(all.length / HELPERS_PAGE_SIZE))));
      setError(null);
    } catch (e) {
      setError(apiErrorText(e, "Failed to load the helpers"));
    }
  }, [client, environmentId]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: reloadSignal re-runs the load on purpose.
  useEffect(() => {
    load();
  }, [load, reloadSignal]);

  const columns: DataTableColumn<EnvironmentHelperSummary>[] = [
    {
      key: "owner",
      header: "Owner",
      render: (h) => (
        <div className="flex flex-col py-1">
          <span>{h.user.display_name}</span>
          <span className="text-xs" style={muted}>
            {h.user.email}
          </span>
        </div>
      ),
    },
    { key: "persona", header: "Persona", render: (h) => h.persona.name },
    {
      key: "name",
      header: "Name",
      className: "font-mono text-xs",
      render: (h) => h.name,
    },
    {
      key: "description",
      header: "Description",
      render: (h) => <span className="text-xs">{h.description}</span>,
    },
    {
      key: "size",
      header: "Size",
      render: (h) => <span className="whitespace-nowrap">{formatBytes(h.byte_size)}</span>,
    },
    {
      key: "last_used",
      header: "Last used",
      render: (h) =>
        h.last_used_at ? (
          <span className="whitespace-nowrap" title={timeLabel(h.last_used_at)}>
            {relativeTime(h.last_used_at)}
          </span>
        ) : (
          <span style={muted}>Never</span>
        ),
    },
    {
      key: "actions",
      header: "",
      width: "190px",
      render: (h) => (
        <div className="flex gap-2">
          <Btn
            size="sm"
            data-agent-id={`btn-view-helper-${h.id}`}
            aria-label={`View the code of ${h.name}`}
            aria-pressed={viewing?.id === h.id}
            onClick={() => setViewing(viewing?.id === h.id ? null : h)}
          >
            View code
          </Btn>
          <Btn
            size="sm"
            variant="danger"
            data-agent-id={`btn-delete-helper-${h.id}`}
            aria-label={`Delete ${h.name} of ${h.user.display_name}`}
            onClick={() => setDeleting(h)}
          >
            Delete
          </Btn>
        </div>
      ),
    },
  ];

  return (
    <Card header={{ title: "Helpers" }}>
      <section
        aria-label="Helpers"
        data-testid="environment-helpers"
        className="flex flex-col gap-3"
      >
        <p className="text-xs" style={muted}>
          Scripts the model saved for itself in this environment. Each is private to one user and
          one persona; you can read and delete them here.
        </p>
        {error && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
        <DataTable
          aria-label="Helpers"
          columns={columns}
          rows={(helpers ?? []).slice((page - 1) * HELPERS_PAGE_SIZE, page * HELPERS_PAGE_SIZE)}
          getRowId={(h) => h.id}
          page={page}
          pageSize={HELPERS_PAGE_SIZE}
          totalCount={helpers?.length ?? 0}
          onPageChange={setPage}
          loading={helpers === null && error === null}
          emptyMessage={helpers === null ? "The helpers could not be loaded." : NO_HELPERS_MESSAGE}
        />
        {viewing && (
          <div className="flex flex-col gap-1">
            <span className="font-mono text-xs" style={muted}>
              {viewing.name}
            </span>
            <HelperCode environmentId={environmentId} helper={viewing} />
          </div>
        )}
      </section>
      {deleting && (
        <DeleteHelperModal
          environmentId={environmentId}
          helper={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            if (viewing?.id === deleting.id) setViewing(null);
            setDeleting(null);
            load();
          }}
        />
      )}
    </Card>
  );
}
