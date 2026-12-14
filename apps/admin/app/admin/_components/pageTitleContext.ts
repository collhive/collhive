"use client";

import { createContext, useContext, useEffect } from "react";

/**
 * The plumbing behind `AdminShell`'s two-level breadcrumb (see `UX.md`'s "Admin Portal — Root Layout" §Breadcrumb for the
 * as-built rule). `PageHeader` publishes its own `title` here on every
 * render via `usePublishPageTitle`; `AdminShell` reads it back to build
 * "<top nav item> / <page title>" for a nested route — with NO per-page
 * wiring: a page gets this for free the moment it renders
 * `<PageHeader title="…">`, same as it already does for the `<h1>`
 * itself. A route → label MAP was considered and
 * rejected: it would need updating by hand every time a new nested route
 * is added, where this self-publishes.
 *
 * **Why the published entry carries the PATHNAME, not just the title:**
 * a route with NO `PageHeader` at all (most pages today) must never show
 * a second breadcrumb level — including right after navigating away FROM
 * a page that had one. Comparing `entry.path` against the reader's own
 * current pathname at READ time (not resetting the entry at some
 * "right" moment on navigation) makes this correct regardless of React's
 * effect ordering between the old page unmounting and the new one
 * mounting: a stale entry from the PREVIOUS route simply fails the
 * comparison the instant the pathname changes, with no reset step to
 * get right.
 *
 * **Why `pathname` is handed down BY THE PROVIDER, not read by
 * `PageHeader` itself via `usePathname()`:** `PageHeader` is rendered
 * directly, with no `AdminShell`/Provider in the tree, by several
 * existing test files (`PageHeader.test.tsx` first among them). Next's
 * real `usePathname()` throws outside an app-router mount context — a
 * second call to it from `PageHeader` would force every one of those
 * tests to mock `next/navigation` just to keep rendering, for a feature
 * they don't otherwise care about. Reading `pathname` off THIS context
 * instead has a harmless, do-nothing default (below), so nothing
 * changes for any test that renders `PageHeader` outside a
 * `<PageTitleContext.Provider>`.
 */
export interface PageTitleContextValue {
  pathname: string;
  publish: (path: string, title: string) => void;
}

function noopPublish() {
  // No Provider in the tree (e.g. PageHeader rendered directly in a
  // test) — publishing has nowhere to go and nothing reads it anyway.
}

export const PageTitleContext = createContext<PageTitleContextValue>({
  pathname: "",
  publish: noopPublish,
});

/**
 * Called by `PageHeader` — publishes `title` for the CURRENT route (the
 * ambient `pathname` the Provider handed down) whenever it's a plain
 * string. A non-string `title` (a page that passes JSX instead) publishes
 * nothing, so the breadcrumb falls back to one level for that route, the
 * same as a page with no `PageHeader` at all.
 */
export function usePublishPageTitle(title: React.ReactNode): void {
  const { pathname, publish } = useContext(PageTitleContext);
  useEffect(() => {
    if (typeof title === "string") publish(pathname, title);
  }, [pathname, title, publish]);
}
