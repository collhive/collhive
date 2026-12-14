"use client";

import { usePublishPageTitle } from "./pageTitleContext";

/**
 * PageHeader — the design's `.pagehead`:
 * Title + optional description on the left, an optional
 * actions slot pinned right. New primitive (no pre-existing page-header
 * component to extend) — pages keep their own hand-rolled `<h1>` until
 * they are migrated onto this one.
 *
 * Also publishes `title` (when it's a plain string)
 * to `PageTitleContext` on every render — the mechanism behind
 * `AdminShell`'s two-level breadcrumb for a nested route ("Users / New
 * user"). See `pageTitleContext.ts`'s own header comment for the full
 * design; nothing here needs to change for a page to opt in beyond
 * already calling `<PageHeader title="…">`, which every page using this
 * component already does.
 */
export function PageHeader({
  title,
  description,
  actions,
}: {
  title: React.ReactNode;
  description?: React.ReactNode;
  actions?: React.ReactNode;
}) {
  usePublishPageTitle(title);
  return (
    <div className="mb-6 flex items-start gap-4">
      <div className="min-w-0 flex-1">
        <h1
          className="text-2xl font-semibold"
          style={{ color: "var(--color-text-primary)", letterSpacing: "-0.01em" }}
        >
          {title}
        </h1>
        {description && (
          <div
            className="mt-1 text-[13px] leading-normal"
            style={{ color: "var(--color-text-secondary)" }}
          >
            {description}
          </div>
        )}
      </div>
      {actions && <div className="ml-auto flex shrink-0 gap-3 pt-1">{actions}</div>}
    </div>
  );
}
