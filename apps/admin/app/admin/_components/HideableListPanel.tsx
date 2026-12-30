"use client";

import { ChevronLeft, ChevronRight } from "lucide-react";
import type { ReactNode } from "react";
import { useCallback } from "react";
import { usePersistedBoolean } from "@/lib/usePersistedBoolean";

interface HideableListPanelProps {
  /** localStorage key for persisting the collapsed state. */
  storageKey: string;
  /** Tailwind width class for the expanded aside. Defaults to "w-80". */
  widthClass?: string;
  /** Title shown in the panel header and used to build aria-labels. */
  title: string;
  /** Optional action(s) rendered on the right side of the header (e.g. an Add button). */
  headerActions?: ReactNode;
  /** Scrollable list body. Rendered inside a flex-1 overflow-y-auto container. */
  children: ReactNode;
  /** Optional footer rendered below the scrollable body (e.g. RBAC's New Role button). */
  footer?: ReactNode;
  /** Extra class(es) added to the scrollable body wrapper (e.g. "p-2"). */
  bodyClassName?: string;
  /** data-agent-id attribute on the <aside> element. */
  dataAgentId?: string;
}

/**
 * A generic hideable left-panel wrapper for admin master-detail pages.
 *
 * Expanded: renders a full-width aside with a collapse toggle in the header.
 * Collapsed: renders a thin w-10 rail with an expand toggle.
 * State is persisted to localStorage under `storageKey`.
 */
export function HideableListPanel({
  storageKey,
  widthClass = "w-80",
  title,
  headerActions,
  children,
  footer,
  bodyClassName = "",
  dataAgentId,
}: HideableListPanelProps) {
  const [collapsed, setCollapsed] = usePersistedBoolean(storageKey);

  const toggle = useCallback(() => {
    setCollapsed((v) => !v);
  }, [setCollapsed]);

  if (collapsed) {
    return (
      <aside
        className="flex w-10 shrink-0 flex-col items-center border-r py-3"
        style={{ borderColor: "var(--color-border-dark)" }}
        data-agent-id={dataAgentId}
      >
        <button
          type="button"
          onClick={toggle}
          aria-label={`Show ${title} list`}
          aria-expanded={false}
          title={`Show ${title} list`}
          className="rounded-none p-1.5 transition-colors hover:bg-[color-mix(in_srgb,var(--color-text-primary)_5%,transparent)]"
          style={{ color: "var(--color-text-muted)" }}
        >
          <ChevronRight size={16} />
        </button>
      </aside>
    );
  }

  return (
    <aside
      className={`flex ${widthClass} max-w-[60%] shrink-0 flex-col border-r`}
      style={{ borderColor: "var(--color-border-dark)" }}
      data-agent-id={dataAgentId}
    >
      <div
        className="flex items-center justify-between border-b p-4"
        style={{ borderColor: "var(--color-border-dark)" }}
      >
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={toggle}
            aria-label={`Hide ${title} list`}
            aria-expanded={true}
            title={`Hide ${title} list`}
            className="rounded-none p-1 transition-colors hover:bg-[color-mix(in_srgb,var(--color-text-primary)_5%,transparent)]"
            style={{ color: "var(--color-text-muted)" }}
          >
            <ChevronLeft size={16} />
          </button>
          <span
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            {title}
          </span>
        </div>
        {headerActions}
      </div>
      <div className={`flex-1 overflow-y-auto${bodyClassName ? ` ${bodyClassName}` : ""}`}>
        {children}
      </div>
      {footer}
    </aside>
  );
}
