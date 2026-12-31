"use client";

import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Inbox } from "lucide-react";
import { Fragment, useEffect, useRef, useState } from "react";
import { Btn } from "./Btn";
import type { RowMenuItem } from "./RowMenu";
import { RowMenu, rowMenuTriggerId } from "./RowMenu";

/**
 * DataTable — the design's `table.modern`/`.tablewrap`/`.pagination`/
 * `.emptystate`: one
 * generic table for every admin list — a sticky, uppercase header row
 * (38px), sortable header cells (`aria-sort`), 44px data rows with a
 * hover wash, an optional trailing kebab column (`RowMenu`), a "1–50 of
 * N" pagination footer, and dedicated loading/empty states. New
 * primitive — pages keep their own hand-rolled tables until
 * they are migrated onto this one.
 */
const DEFAULT_CELL_CLASSNAME = "text-sm text-[var(--color-text-primary)]";

export interface DataTableColumn<T> {
  key: string;
  header: string;
  sortable?: boolean;
  render: (row: T) => React.ReactNode;
  /** e.g. `"font-mono text-xs"` for a monospace cell (IDs, timestamps, status codes). */
  className?: string;
  /**
   * A fixed `<col>` width (e.g. `"64px"`) — only meaningful when `layout="fixed"`
   * Omit on the one column that
   * should absorb the remaining space; browsers correctly distribute
   * leftover width to a column with no declared width in a fixed-layout
   * table, which is exactly the "one flexible column, others pinned"
   * shape a narrow rail (e.g. the Access page's 272px roles list) needs.
   * Meaningless, and ignored, under the default `layout="auto"`.
   */
  width?: string;
}

export interface DataTableProps<T> {
  columns: DataTableColumn<T>[];
  rows: T[];
  getRowId: (row: T) => string;
  /** The currently sorted column's `key`, or `null` for unsorted. */
  sortKey?: string | null;
  sortDirection?: "asc" | "desc";
  onSortChange?: (key: string) => void;
  /** When given, renders a trailing kebab column built from `RowMenu`. */
  rowMenu?: (row: T) => RowMenuItem[];
  rowMenuLabel?: (row: T) => string;
  /**
   * The kebab column's own `<col>` width — only meaningful together with
   * `layout="fixed"` and only when `rowMenu` is given. Has no default: a fixed-layout table with a
   * `rowMenu` and no explicit `rowMenuColumnWidth` renders no `<colgroup>`
   * entry for it, which is a caller bug (the kebab column would then get
   * NO declared width in a fixed layout, and — same as any other
   * undeclared column — absorb leftover space unpredictably); always
   * pass one alongside `layout="fixed"` + `rowMenu`.
   */
  rowMenuColumnWidth?: string;
  /**
   * `"auto"` (default, unchanged) sizes every column from its own
   * content, exactly as before this prop existed — the classic HTML
   * table behaviour, and the right one for a table with room to grow.
   * `"fixed"` locks each
   * column's width to its `DataTableColumn.width` (or the leftover space,
   * for the one column with none) via a `<colgroup>`, REGARDLESS of
   * content — the fix for a narrow, width-constrained rail (e.g. the
   * Access page's 272px roles list) whose auto-computed content width
   * used to overflow the container it was pinned inside, pushing the
   * trailing `RowMenu` kebab off-screen. A column's own truncation
   * (e.g. a `truncate`-classed name span) only actually truncates in
   * `"fixed"` layout — in `"auto"` layout a cell's width is computed
   * FROM its content, so there is nothing for `overflow:hidden` to clip
   * against.
   */
  layout?: "auto" | "fixed";
  /**
   * Applies the same persistent background wash `DataTable` already uses
   * for a hovered row to whichever
   * row's `getRowId` result matches — e.g. the Access page's currently
   * selected role, matching the design's open-row state (a selected
   * row reads identically to a hovered one).
   * Additive — omitted, every existing consumer is unaffected.
   */
  selectedRowId?: string | null;
  page: number;
  pageSize: number;
  totalCount: number;
  onPageChange: (page: number) => void;
  loading?: boolean;
  emptyMessage?: string;
  emptyAction?: { label: string; onClick: () => void };
  "aria-label"?: string;
  /**
   * When this returns non-`null`/`undefined` for a row, its content
   * REPLACES that row's own cells entirely — same row, same 44px height,
   * spanning every column (`colSpan`) — e.g. an `InlineRevealBand`
   * standing in for the row it belongs to (that primitive's own doc:
   * "replaces a table row in place … no reflow"). Checked before the
   * row's normal `columns` rendering; the caller's own closures decide
   * which row (if any) is active, so this needs no separate "which row"
   * prop of its own. Additive — omitted, every existing consumer renders
   * exactly as before.
   */
  renderRowContent?: (row: T) => React.ReactNode | null | undefined;
  /**
   * When this returns non-`null`/`undefined` for a row, its content
   * renders as an ADDITIONAL `<tr>` directly below that row, spanning
   * every column — e.g. an `InlineEditorBand`/`InlinePanel` expanding
   * beneath the row it's attached to (unlike `renderRowContent`, the row
   * above stays visible). Additive — omitted, every existing consumer
   * renders exactly as before.
   */
  renderBelowRow?: (row: T) => React.ReactNode | null | undefined;
  /**
   * Suppresses the "1–N of Total" pagination footer entirely — for a small, single-purpose table that isn't
   * really "paginated" at all (e.g. the Users page's own pinned row for a
   * just-created user, always exactly one row regardless of the main
   * table's own page/filters). Additive — omitted, every existing
   * consumer renders the footer exactly as before.
   */
  hideFooter?: boolean;
  /**
   * Suppresses the `<thead>` entirely — for a table that sits directly above another
   * `DataTable` using the SAME `columns` (e.g. the Users page's own
   * pinned-row table, immediately followed by the filter bar and the
   * main table): a second, identical header row read as visual noise/
   * redundancy rather than useful structure. Additive — omitted, every
   * existing consumer renders the header exactly as before.
   */
  hideHeader?: boolean;
}

export function DataTable<T>({
  columns,
  rows,
  getRowId,
  sortKey = null,
  sortDirection = "asc",
  onSortChange,
  rowMenu,
  rowMenuLabel = () => "Row actions",
  rowMenuColumnWidth,
  layout = "auto",
  selectedRowId = null,
  page,
  pageSize,
  totalCount,
  onPageChange,
  loading = false,
  emptyMessage = "Nothing to show.",
  emptyAction,
  "aria-label": ariaLabel,
  renderRowContent,
  renderBelowRow,
  hideFooter = false,
  hideHeader = false,
}: DataTableProps<T>) {
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const frameRef = useRef<HTMLDivElement>(null);
  // Whether the table is wider than its frame right now. Only then does the frame become a
  // keyboard stop (a scrollable region), so a table that fits keeps today's tab order.
  const [scrollable, setScrollable] = useState(false);
  useEffect(() => {
    const frame = frameRef.current;
    if (!frame || typeof ResizeObserver === "undefined") return;
    const measure = () => setScrollable(frame.scrollWidth > frame.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(frame);
    if (frame.firstElementChild) observer.observe(frame.firstElementChild);
    return () => observer.disconnect();
  }, []);
  const columnCount = columns.length + (rowMenu ? 1 : 0);
  const pageCount = Math.max(1, Math.ceil(totalCount / pageSize));
  const start = totalCount === 0 ? 0 : (page - 1) * pageSize + 1;
  const end = totalCount === 0 ? 0 : Math.min(page * pageSize, totalCount);

  const thStyle: React.CSSProperties = {
    position: "sticky",
    top: 0,
    background: "var(--color-surface-elevated)",
    textAlign: "left",
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: "0.06em",
    textTransform: "uppercase",
    color: "var(--color-text-secondary)",
    padding: "0 16px",
    height: 38,
    borderBottom: "1px solid var(--color-border-dark)",
  };

  return (
    // min-w-0: as a flex/grid item the table's own width must not set the page's minimum.
    <div className="min-w-0">
      {/* The scroll frame: a table wider than the page column scrolls here, never the
          page. Popovers inside a row (RowMenu, tooltips) are placed `fixed` so this
          frame does not clip them. While it scrolls it is a labelled, focusable
          region, so keyboard users can scroll it even where a column has no control;
          while the table fits it adds no tab stop. */}
      <div
        ref={frameRef}
        data-testid="data-table-frame"
        data-scroll-x
        {...(scrollable ? { tabIndex: 0, role: "region", "aria-label": ariaLabel } : {})}
        className="rounded-none"
        style={{ border: "1px solid var(--color-border-dark)", overflowX: "auto" }}
      >
        <table
          aria-label={ariaLabel}
          className="w-full border-collapse rounded-none"
          style={{ tableLayout: layout }}
        >
          {layout === "fixed" && (
            <colgroup>
              {columns.map((col) => (
                <col key={col.key} style={{ width: col.width }} />
              ))}
              {rowMenu && <col style={{ width: rowMenuColumnWidth }} />}
            </colgroup>
          )}
          {!hideHeader && (
            <thead>
              <tr>
                {columns.map((col) => {
                  const isSorted = sortKey === col.key;
                  const ariaSort = isSorted
                    ? sortDirection === "asc"
                      ? "ascending"
                      : "descending"
                    : "none";
                  return (
                    <th
                      key={col.key}
                      style={thStyle}
                      aria-sort={col.sortable ? ariaSort : undefined}
                    >
                      {col.sortable ? (
                        <button
                          type="button"
                          onClick={() => onSortChange?.(col.key)}
                          className="inline-flex items-center gap-1"
                          style={{
                            color: "inherit",
                            fontSize: "inherit",
                            fontWeight: "inherit",
                            letterSpacing: "inherit",
                            textTransform: "inherit",
                            background: "none",
                            border: "none",
                            padding: 0,
                            cursor: "pointer",
                          }}
                        >
                          {col.header}
                          {isSorted &&
                            (sortDirection === "asc" ? (
                              <ChevronUp size={11} />
                            ) : (
                              <ChevronDown size={11} />
                            ))}
                        </button>
                      ) : (
                        col.header
                      )}
                    </th>
                  );
                })}
                {/* Aria-label alone: an sr-only span inside would be dead
                  weight — a <th>'s aria-label already wins over its
                  text content for the accessible name computation, so
                  the extra element added nothing. */}
                {rowMenu && <th style={thStyle} aria-label="Actions" />}
              </tr>
            </thead>
          )}
          <tbody>
            {loading ? (
              <tr>
                <td colSpan={columnCount} style={{ padding: 0 }}>
                  <div
                    role="status"
                    className="flex items-center justify-center gap-3 py-8 text-sm"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    Loading…
                  </div>
                </td>
              </tr>
            ) : rows.length === 0 ? (
              <tr>
                <td colSpan={columnCount} style={{ padding: 0 }}>
                  <div className="flex flex-col items-center gap-3 py-8">
                    <Inbox size={28} style={{ color: "var(--color-text-muted)" }} />
                    <p className="text-[13px]" style={{ color: "var(--color-text-muted)" }}>
                      {emptyMessage}
                    </p>
                    {emptyAction && (
                      <Btn variant="primary" onClick={emptyAction.onClick}>
                        {emptyAction.label}
                      </Btn>
                    )}
                  </div>
                </td>
              </tr>
            ) : (
              rows.map((row) => {
                const id = getRowId(row);
                const overrideContent = renderRowContent?.(row);
                // `!= null`, not bare truthiness — the prop docs promise "non-
                // null/undefined", and a bare `if (overrideContent)`
                // would also swallow a legitimately falsy-but-real
                // ReactNode (`""`, `0`).
                if (overrideContent != null) {
                  return (
                    <tr key={id} data-agent-id={id} tabIndex={-1} style={{ height: 44 }}>
                      <td colSpan={columnCount} style={{ padding: 0 }}>
                        {overrideContent}
                      </td>
                    </tr>
                  );
                }
                const belowContent = renderBelowRow?.(row);
                return (
                  <Fragment key={id}>
                    <tr
                      data-agent-id={id}
                      // A bare
                      // <tr> is never focusable, so the admin-assistant's
                      // focus_element (backend/hooks/useAgentActions.ts's
                      // focusAndScroll -> el.focus()) was a silent no-op
                      // on every DataTable-based page — measured live,
                      // focus never left <body>. tabIndex={-1} makes the
                      // row programmatically focusable (never Tab-
                      // reachable, since -1 is excluded from the normal
                      // tab sequence) without adding a stop no keyboard
                      // user asked for.
                      tabIndex={-1}
                      onMouseEnter={() => setHoveredId(id)}
                      onMouseLeave={() => setHoveredId((cur) => (cur === id ? null : cur))}
                      style={{
                        height: 44,
                        borderBottom: "1px solid var(--color-border-dark)",
                        background:
                          hoveredId === id || selectedRowId === id
                            ? "color-mix(in srgb, var(--color-text-primary) 3%, transparent)"
                            : undefined,
                      }}
                    >
                      {columns.map((col) => (
                        <td
                          key={col.key}
                          // No className+inline-style merge: an inline style
                          // ALWAYS wins over a class, so a column's own
                          // `className` (e.g. "font-mono text-xs
                          // text-[var(--color-text-secondary)]" for
                          // Last-login) could never actually override the
                          // font-size/colour this used to hardcode inline
                          // — the column's className now replaces the
                          // default wholesale instead of losing to it.
                          className={col.className ?? DEFAULT_CELL_CLASSNAME}
                          style={{ padding: "0 16px", verticalAlign: "middle" }}
                        >
                          {col.render(row)}
                        </td>
                      ))}
                      {rowMenu && (
                        <td style={{ padding: "0 16px", textAlign: "right" }}>
                          <RowMenu
                            items={rowMenu(row)}
                            aria-label={rowMenuLabel(row)}
                            triggerId={rowMenuTriggerId(id)}
                          />
                        </td>
                      )}
                    </tr>
                    {belowContent != null && (
                      <tr>
                        <td colSpan={columnCount} style={{ padding: 0 }}>
                          {belowContent}
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })
            )}
          </tbody>
        </table>
      </div>
      {!hideFooter && (
        <div className="mt-4 flex items-center justify-between">
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {totalCount === 0 ? "0 of 0" : `${start}–${end} of ${totalCount}`}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              aria-label="Previous page"
              disabled={page <= 1}
              onClick={() => onPageChange(page - 1)}
              className="inline-flex h-7 w-7 items-center justify-center rounded-none disabled:opacity-35"
              style={{
                border: "1px solid var(--color-border-dark)",
                color: "var(--color-text-secondary)",
              }}
            >
              <ChevronLeft size={13} />
            </button>
            <button
              type="button"
              aria-label="Next page"
              disabled={page >= pageCount || totalCount === 0}
              onClick={() => onPageChange(page + 1)}
              className="inline-flex h-7 w-7 items-center justify-center rounded-none disabled:opacity-35"
              style={{
                border: "1px solid var(--color-border-dark)",
                color: "var(--color-text-secondary)",
              }}
            >
              <ChevronRight size={13} />
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
