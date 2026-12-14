"use client";

import { SectionTabs } from "@/app/admin/_components/SectionTabs";

// The Automations section shell: one
// section under a single "Automations" nav item, three tabs underneath —
// Skills | Blocks | Automations — as a tab strip. Each tab is a REAL route (not
// client-side tab state) so a link/bookmark to any tab survives a reload —
// see UX.md for why. The bare `/admin/automations` has no page of its own
// — `next.config.ts` redirects it to the Blocks tab (307, deliberately
// NOT permanent — the nav item's own href points straight at
// /admin/automations/blocks and never traverses this redirect, but the
// route itself needs to stay changeable without fighting a browser's
// cached 308; see the comment in next.config.ts). `/admin/skills`
// redirects to the Skills tab below as a genuine, permanent (308)
// retirement — nothing links to that path any more. The third tab's
// route is `workflows`, not `automations` (which would double the parent
// segment, `/admin/automations/automations`) — see UX.md for the naming
// reasoning. The strip itself is the shared `SectionTabs`, also used by Providers | Chains.
const TABS = [
  { href: "/admin/automations/skills", label: "Skills" },
  { href: "/admin/automations/blocks", label: "Blocks" },
  { href: "/admin/automations/workflows", label: "Automations" },
] as const;

export default function AutomationsLayout({ children }: { children: React.ReactNode }) {
  return (
    <SectionTabs tabs={TABS} agentIdPrefix="automations-tab">
      {children}
    </SectionTabs>
  );
}
