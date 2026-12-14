"use client";

import type { SectionTab } from "@/app/admin/_components/SectionTabs";
import { SectionTabs } from "@/app/admin/_components/SectionTabs";

// The Providers section's tab strip: Providers |
// Chains, on the shared `SectionTabs` (the Automations section's shell —
// each tab a REAL route, so a link or bookmark to the Chains tab survives a
// reload). "Providers" owns `/admin/providers` and everything under it
// except the Chains tab (`/admin/providers/new` included).
const CHAINS_PREFIX = "/admin/providers/chains";

const TABS = [
  { href: "/admin/providers", label: "Providers" },
  { href: CHAINS_PREFIX, label: "Chains" },
] as const;

function onChains(pathname: string): boolean {
  return pathname === CHAINS_PREFIX || pathname.startsWith(`${CHAINS_PREFIX}/`);
}

function isActive(tab: SectionTab, pathname: string): boolean {
  return tab.href === CHAINS_PREFIX ? onChains(pathname) : !onChains(pathname);
}

export default function ProvidersLayout({ children }: { children: React.ReactNode }) {
  return (
    <SectionTabs tabs={TABS} agentIdPrefix="providers-tab" isActive={isActive}>
      {children}
    </SectionTabs>
  );
}
