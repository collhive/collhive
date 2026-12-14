"use client";

import { ApiError } from "@collhive/api-client";
import type { AuditEventResponse } from "@collhive/types";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { FilterRow } from "@/app/admin/_components/FilterRow";
import { fieldControlStyle } from "@/app/admin/_components/fieldControlStyle";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { StatusBadge } from "@/app/admin/_components/StatusBadge";
import { useClient } from "@/lib/client";
import { ActionCell } from "./ActionCell";
import { ClickableCell } from "./ClickableCell";
import { EventDetails } from "./EventDetails";
import {
  blockedReason,
  effectiveRange,
  filtersFromParams,
  filtersToQueryString,
  MAX_Q_LENGTH,
  rangeError,
  requestParams,
  STATUS_OPTIONS,
  type ToolCallsFilters,
} from "./toolCallsSearch";
import { UserAvatar } from "./UserAvatar";

const SEARCH_DEBOUNCE_MS = 300;
const PAGE_SIZE = 100;

const RANGE_ERROR_ID = "tool-calls-range-error";

/** The server's message on a 422 (only when it is a string: FastAPI's own
 * validation errors carry a list, which must never reach the DOM). */
function errorText(e: unknown): string {
  if (e instanceof ApiError && e.status === 422 && typeof e.detail === "string" && e.detail) {
    return e.detail;
  }
  return "Could not load the audit events. Try again.";
}

/** The row's date and time, compact: "Oct 28" over "14:03:21". */
function renderWhen(iso: string) {
  const d = new Date(iso);
  return (
    <span className="flex flex-col leading-tight">
      <span style={{ color: "var(--color-text-muted)" }}>
        {d.toLocaleDateString(undefined, { month: "short", day: "numeric" })}
      </span>
      <span>{d.toLocaleTimeString()}</span>
    </span>
  );
}

/**
 * The Audit Log's "Employee Tool Calls" tab (migrated onto
 * the shared primitives):
 * `FilterRow` (search + a status filter) and the events list on the shared `DataTable`. The
 * expandable row (already inline before this change) is unchanged in
 * substance — restyled onto `DataTable`'s `renderBelowRow`, now rendered
 * inside the shared `InlinePanel` primitive.
 *
 * The search runs on the server, over names only (user, skill,
 * tool, server), with keyset paging ("Load more") and a date range (default
 * the last 30 days, at most 90). The filters live in the URL query
 * (`q`, `status`, `from`, `to`) so a reload or a link reproduces the view; the
 * search box is debounced. Needs a Suspense boundary above it (`useSearchParams`).
 */

export function ToolCallsTab() {
  const client = useClient();
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const filters = filtersFromParams(searchParams);
  const { q: urlQ, status: urlStatus, from: urlFrom, to: urlTo } = filters;

  const [events, setEvents] = useState<AuditEventResponse[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [searchInput, setSearchInput] = useState(urlQ);
  const [statusFilterFocused, setStatusFilterFocused] = useState(false);
  const [fromFocused, setFromFocused] = useState(false);
  const [toFocused, setToFocused] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);
  const requestId = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const pushedQ = useRef(urlQ);
  // "Today" is read once, so the default window and the paging cursors do not drift.
  const today = useRef(new Date()).current;

  const rangeMessage = rangeError(filters, today);
  const blocked = blockedReason(filters, today);
  const [fromValue, toValue] = effectiveRange(filters, today);

  const setFilters = useCallback(
    (next: ToolCallsFilters) => {
      const qs = filtersToQueryString(next);
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [router, pathname]
  );

  // The URL is the source of truth: follow it when it changes under us (Back, a link).
  useEffect(() => {
    if (urlQ !== pushedQ.current) {
      pushedQ.current = urlQ;
      setSearchInput(urlQ);
    }
  }, [urlQ]);

  // Debounce the search box into the URL.
  useEffect(() => {
    if (searchInput === urlQ) return;
    const t = setTimeout(() => {
      pushedQ.current = searchInput;
      setFilters({ q: searchInput, status: urlStatus, from: urlFrom, to: urlTo });
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [searchInput, urlQ, urlStatus, urlFrom, urlTo, setFilters]);

  const fetchPage = useCallback(
    async (signal: AbortSignal, cursor?: string) => {
      const params = requestParams({ q: urlQ, status: urlStatus, from: urlFrom, to: urlTo }, today);
      return client.admin.listAuditEvents({ ...params, limit: PAGE_SIZE, cursor }, { signal });
    },
    [client, urlQ, urlStatus, urlFrom, urlTo, today]
  );

  useEffect(() => {
    // A new first page supersedes everything in flight, Load more included.
    controller.current?.abort();
    const id = ++requestId.current;
    setLoadingMore(false);
    setNextCursor(null);
    setLoadError(null);
    if (blocked) {
      controller.current = null;
      setEvents([]);
      setLoading(false);
      return;
    }
    const ctl = new AbortController();
    controller.current = ctl;
    setLoading(true);
    fetchPage(ctl.signal)
      .then((page) => {
        if (id !== requestId.current) return;
        setEvents(page.items);
        setNextCursor(page.next_cursor ?? null);
      })
      .catch((e) => {
        if (id !== requestId.current) return;
        setEvents([]);
        setNextCursor(null);
        setLoadError(errorText(e));
      })
      .finally(() => {
        if (id === requestId.current) setLoading(false);
      });
    return () => ctl.abort();
  }, [fetchPage, blocked]);

  function loadMore() {
    if (!nextCursor || blocked) return;
    const id = requestId.current;
    const ctl = new AbortController();
    controller.current = ctl;
    setLoadingMore(true);
    setLoadError(null);
    fetchPage(ctl.signal, nextCursor)
      .then((page) => {
        if (id !== requestId.current) return;
        setEvents((prev) => [...prev, ...page.items]);
        setNextCursor(page.next_cursor ?? null);
      })
      .catch((e) => {
        if (id === requestId.current) setLoadError(errorText(e));
      })
      .finally(() => {
        if (id === requestId.current) setLoadingMore(false);
      });
  }

  const filtered = events;

  function toggle(id: string) {
    setExpanded((prev) => (prev === id ? null : id));
  }

  const columns: DataTableColumn<AuditEventResponse>[] = [
    {
      key: "time",
      header: "Time",
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (e) => (
        <ClickableCell onClick={() => toggle(e.id)}>{renderWhen(e.timestamp)}</ClickableCell>
      ),
    },
    {
      key: "user",
      header: "User",
      render: (e) => (
        <ClickableCell onClick={() => toggle(e.id)}>
          <div className="flex items-center gap-2">
            <UserAvatar userId={e.user_id} displayName={e.user_display_name} email={e.user_email} />
            <div className="flex flex-col">
              <span className="text-sm text-[var(--color-text-primary)]">
                {e.user_display_name ?? e.user_email ?? e.user_id}
              </span>
              {(e.user_display_name ?? e.user_email) && (
                <span
                  className="font-mono text-xs"
                  style={{ color: "var(--color-text-muted)" }}
                  title={e.user_id}
                >
                  {e.user_id.slice(0, 8)}…
                </span>
              )}
            </div>
          </div>
        </ClickableCell>
      ),
    },
    {
      key: "action",
      header: "Action",
      render: (e) => (
        <ClickableCell onClick={() => toggle(e.id)}>
          <ActionCell event={e} />
        </ClickableCell>
      ),
    },
    {
      key: "system",
      header: "System",
      render: (e) => (
        <ClickableCell onClick={() => toggle(e.id)}>
          <span className="text-sm" style={{ color: "var(--color-text-secondary)" }}>
            {e.mcp_server ?? "—"}
          </span>
        </ClickableCell>
      ),
    },
    {
      key: "status",
      header: "Status",
      render: (e) => (
        <ClickableCell onClick={() => toggle(e.id)}>
          <StatusBadge status={e.status} />
        </ClickableCell>
      ),
    },
  ];

  function renderBelowRow(e: AuditEventResponse) {
    if (expanded !== e.id) return null;
    return (
      <InlinePanel title="Event Details" onClose={() => setExpanded(null)}>
        <EventDetails event={e} />
      </InlinePanel>
    );
  }

  const describedBy = rangeMessage ? RANGE_ERROR_ID : undefined;
  const dateStyle = (focused: boolean) => ({
    ...fieldControlStyle({ focused, error: Boolean(rangeMessage) }),
    width: "auto",
  });

  return (
    <div className="flex flex-col gap-4">
      <FilterRow
        search={{
          value: searchInput,
          onChange: setSearchInput,
          placeholder: "Search by user, skill, tool or server…",
          "aria-label": "Search audit events",
          maxLength: MAX_Q_LENGTH,
        }}
      >
        <select
          value={urlStatus}
          onChange={(e) =>
            setFilters({ q: searchInput, status: e.target.value, from: urlFrom, to: urlTo })
          }
          onFocus={() => setStatusFilterFocused(true)}
          onBlur={() => setStatusFilterFocused(false)}
          aria-label="Filter by status"
          className="text-xs"
          style={{ ...fieldControlStyle({ focused: statusFilterFocused }), width: "auto" }}
        >
          {STATUS_OPTIONS.map((o) => (
            <option
              key={o.value}
              value={o.value}
              style={{ background: "var(--color-surface-elevated)" }}
            >
              {o.label}
            </option>
          ))}
        </select>
        <label
          className="flex items-center gap-2 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          From
          <input
            type="date"
            aria-label="From date"
            value={fromValue}
            max={toValue}
            aria-invalid={rangeMessage ? true : undefined}
            aria-describedby={describedBy}
            onFocus={() => setFromFocused(true)}
            onBlur={() => setFromFocused(false)}
            onChange={(e) =>
              setFilters({ q: searchInput, status: urlStatus, from: e.target.value, to: urlTo })
            }
            className="text-xs"
            style={dateStyle(fromFocused)}
          />
        </label>
        <label
          className="flex items-center gap-2 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          To
          <input
            type="date"
            aria-label="To date"
            value={toValue}
            min={fromValue}
            aria-invalid={rangeMessage ? true : undefined}
            aria-describedby={describedBy}
            onFocus={() => setToFocused(true)}
            onBlur={() => setToFocused(false)}
            onChange={(e) =>
              setFilters({ q: searchInput, status: urlStatus, from: urlFrom, to: e.target.value })
            }
            className="text-xs"
            style={dateStyle(toFocused)}
          />
        </label>
      </FilterRow>

      {(rangeMessage || loadError) && (
        <p
          id={rangeMessage ? RANGE_ERROR_ID : undefined}
          role="alert"
          className="text-sm"
          style={{ color: "var(--color-error)" }}
        >
          {rangeMessage ?? loadError}
        </p>
      )}
      {!rangeMessage && blocked && (
        <p role="status" className="text-sm" style={{ color: "var(--color-text-muted)" }}>
          {blocked}
        </p>
      )}

      <DataTable
        aria-label="Employee tool calls"
        columns={columns}
        rows={filtered}
        getRowId={(e) => e.id}
        page={1}
        pageSize={Math.max(filtered.length, 1)}
        totalCount={filtered.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage={blocked ? "Nothing to show yet." : "No events found."}
        renderBelowRow={renderBelowRow}
      />

      {nextCursor && !blocked && (
        <div className="flex justify-center">
          <Btn variant="secondary" onClick={loadMore} disabled={loadingMore}>
            {loadingMore ? "Loading…" : "Load more"}
          </Btn>
        </div>
      )}
    </div>
  );
}
