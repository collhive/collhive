"use client";

import type { EnvironmentEndedSessionSummary } from "@collhive/types";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { BtnLink } from "@/app/admin/_components/BtnLink";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { useClient } from "@/lib/client";
import {
  ENDED_SANDBOXES_PAGE_SIZE,
  endedReasonLabel,
  NO_ENDED_SANDBOXES_MESSAGE,
  ownerLabel,
  sandboxName,
  sandboxViewHref,
  timeLabel,
} from "@/lib/runningSandboxes";
import { usePolledRead } from "./usePolledRead";

const muted = { color: "var(--color-text-muted)" } as const;

// An older backend reads `/sessions/ended` as a session id and answers 422;
// a missing route is a 404. Both mean "not on this server".
function isUnavailable(e: unknown): boolean {
  const status = e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
  return status === 404 || status === 422;
}

/**
 * "Recently ended" under the Running sandboxes table: the
 * sandboxes that ended in the last 7 days, newest first, paged by the server.
 * Nothing is deleted — older ended sandboxes keep their View page. Read like
 * the running list (`usePolledRead`, every 10 s); `reloadKey` asks for an
 * extra read when a sandbox was just stopped.
 */
export function RecentlyEndedSandboxes({ reloadKey }: { reloadKey: number }) {
  const client = useClient();
  const [page, setPage] = useState(1);
  const fetchPage = useCallback(
    () =>
      client.admin.listEndedEnvironmentSessions({
        limit: ENDED_SANDBOXES_PAGE_SIZE,
        offset: (page - 1) * ENDED_SANDBOXES_PAGE_SIZE,
      }),
    [client, page]
  );
  const { data, loading, loaded, error, gone, refresh } = usePolledRead(fetchPage, {
    isUnavailable,
    unavailableMessage: "Recently ended sandboxes are not available on this server.",
    errorFallback: "Failed to load the recently ended sandboxes",
  });

  // Rows age out of the window while the page is open: a page past the last
  // one moves back to it (the read after it shows its rows).
  const lastPage = Math.max(1, Math.ceil((data?.total ?? 0) / ENDED_SANDBOXES_PAGE_SIZE));
  useEffect(() => {
    if (loaded && page > lastPage) setPage(lastPage);
  }, [loaded, page, lastPage]);

  // Read the new page / after a stop, once the first read has gone out.
  const seen = useRef({ page, reloadKey });
  useEffect(() => {
    if (seen.current.page === page && seen.current.reloadKey === reloadKey) return;
    seen.current = { page, reloadKey };
    refresh();
  }, [page, reloadKey, refresh]);

  const columns: DataTableColumn<EnvironmentEndedSessionSummary>[] = [
    {
      key: "environment",
      header: "Environment",
      render: (s) => (
        <Link
          href={sandboxViewHref(s.id)}
          className="hover:underline"
          style={{ color: "var(--color-text-primary)" }}
        >
          {s.environment.display_name}
        </Link>
      ),
    },
    {
      key: "user",
      header: "User",
      render: (s) => (
        <div className="flex flex-col py-1">
          <span>{s.user.display_name}</span>
          <span className="text-xs" style={muted}>
            {s.user.email}
          </span>
        </div>
      ),
    },
    {
      key: "used_by",
      header: "Used by",
      render: (s) => <span className="whitespace-nowrap">{ownerLabel(s.owner_kind)}</span>,
    },
    {
      key: "started",
      header: "Started",
      render: (s) => (
        <span className="whitespace-nowrap" title={timeLabel(s.started_at)}>
          {relativeTime(s.started_at)}
        </span>
      ),
    },
    {
      key: "ended",
      header: "Ended",
      render: (s) => (
        <span className="whitespace-nowrap" title={timeLabel(s.ended_at)}>
          {relativeTime(s.ended_at)}
        </span>
      ),
    },
    {
      key: "why",
      header: "Why",
      render: (s) => endedReasonLabel(s.ended_reason),
    },
    {
      key: "actions",
      header: "",
      width: "88px",
      render: (s) => (
        <BtnLink
          href={sandboxViewHref(s.id)}
          data-agent-id={`btn-view-ended-sandbox-${s.id}`}
          aria-label={`View the ended ${sandboxName(s.environment.display_name)} of ${s.user.display_name}`}
        >
          View
        </BtnLink>
      ),
    },
  ];

  if (gone) return null;
  const items = data?.items ?? [];
  return (
    <section aria-label="Recently ended sandboxes" className="flex flex-col gap-3">
      <div>
        <h2 className="text-lg font-semibold" style={{ color: "var(--color-text-primary)" }}>
          Recently ended
        </h2>
        <p className="mt-1 text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          Sandboxes that ended in the last {data?.window_days ?? 7} days. Older ones keep their
          page; nothing is deleted.
        </p>
      </div>
      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <DataTable
        aria-label="Recently ended sandboxes"
        columns={columns}
        rows={items}
        getRowId={(s) => s.id}
        page={page}
        pageSize={ENDED_SANDBOXES_PAGE_SIZE}
        totalCount={data?.total ?? 0}
        onPageChange={setPage}
        loading={loading}
        emptyMessage={
          loaded ? NO_ENDED_SANDBOXES_MESSAGE : "The recently ended sandboxes could not be loaded."
        }
      />
    </section>
  );
}
