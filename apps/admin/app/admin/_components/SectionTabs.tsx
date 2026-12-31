"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

export interface SectionTab {
  href: string;
  label: string;
}

/**
 * SectionTabs — a section's route-per-tab strip plus the area under it
 * (extracted from the Automations section shell, now shared with
 * Providers | Chains). Each tab is a REAL
 * route (a link or bookmark survives a reload — UX.md §Automations section
 * shell): active tab gold text + a 2px gold underline, inactive
 * `--color-text-secondary` + a transparent one, `aria-current="page"` on the
 * active link, `data-agent-id="<agentIdPrefix>-<label lowercased>"`.
 *
 * `isActive` decides which tab is current for the pathname; the default is
 * an exact match (Automations). Providers passes a prefix rule so
 * `/admin/providers/new` keeps "Providers" current.
 */
export function SectionTabs({
  tabs,
  agentIdPrefix,
  isActive = (tab, pathname) => pathname === tab.href,
  children,
}: {
  tabs: readonly SectionTab[];
  agentIdPrefix: string;
  isActive?: (tab: SectionTab, pathname: string) => boolean;
  children: React.ReactNode;
}) {
  const pathname = usePathname();

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div
        data-scroll-x
        className="flex shrink-0 items-center gap-6 overflow-x-auto border-b px-6"
        style={{ borderColor: "var(--color-border-dark)" }}
      >
        {tabs.map((tab) => {
          const active = isActive(tab, pathname);
          return (
            <Link
              key={tab.href}
              href={tab.href}
              aria-current={active ? "page" : undefined}
              data-agent-id={`${agentIdPrefix}-${tab.label.toLowerCase()}`}
              className="shrink-0 whitespace-nowrap px-0.5 py-3 text-[13px]"
              style={{
                fontWeight: active ? 600 : 400,
                color: active ? "var(--color-accent-text)" : "var(--color-text-secondary)",
                borderBottom: active
                  ? "2px solid var(--color-warm-authority)"
                  : "2px solid transparent",
              }}
            >
              {tab.label}
            </Link>
          );
        })}
      </div>
      <div className="flex min-h-0 flex-1 overflow-hidden">{children}</div>
    </div>
  );
}
