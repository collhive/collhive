"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import type { ReactNode } from "react";

interface CollapsibleSectionProps {
  label: string;
  count?: number;
  isExpanded: boolean;
  onToggle: () => void;
  children: ReactNode;
  headerRight?: ReactNode;
}

export function CollapsibleSection({
  label,
  count,
  isExpanded,
  onToggle,
  children,
  headerRight,
}: CollapsibleSectionProps) {
  return (
    <div>
      <div
        className="flex flex-wrap items-center justify-between gap-y-1 px-3 py-2"
        style={{ borderBottom: "1px solid var(--color-border-dark)" }}
      >
        <div className="flex min-w-[min(10rem,100%)] flex-1 items-center gap-1.5">
          <button
            type="button"
            aria-label={isExpanded ? "Collapse section" : "Expand section"}
            aria-expanded={isExpanded}
            onClick={onToggle}
            className="flex shrink-0 items-center rounded-none p-0.5 transition-colors hover:opacity-80"
            style={{ color: "var(--color-text-muted)" }}
          >
            {isExpanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          </button>
          <span className="truncate text-xs font-semibold text-[var(--color-text-primary)]">
            {label}
            {count !== undefined && (
              <span style={{ color: "var(--color-text-muted)" }}> ({count})</span>
            )}
          </span>
        </div>
        {headerRight && (
          <div className="flex max-w-full flex-wrap items-center gap-1">{headerRight}</div>
        )}
      </div>
      {isExpanded && <div>{children}</div>}
    </div>
  );
}
