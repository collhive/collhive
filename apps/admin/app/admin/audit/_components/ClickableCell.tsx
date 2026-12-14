"use client";

/**
 * Wraps a `DataTable` column's rendered content so clicking anywhere
 * within the cell fires `onClick` — the design draws the WHOLE audit row
 * as `tr.hoverable` clickable (to expand its detail panel); `DataTable`'s
 * own column contract only lets a column supply cell CONTENT, not a
 * handler on the row's `<tr>` itself, so each column's content carries
 * the identical click handler instead.
 */
export function ClickableCell({
  onClick,
  children,
}: {
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="block h-full w-full py-1 text-left"
      style={{ cursor: "pointer" }}
    >
      {children}
    </button>
  );
}
