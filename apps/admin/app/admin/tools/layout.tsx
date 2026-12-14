"use client";

import type { SectionTab } from "@/app/admin/_components/SectionTabs";
import { SectionTabs } from "@/app/admin/_components/SectionTabs";

// The Tools section's tab strip (decision 2026-10-20): MCP
// servers | Environments | Built-in, on the shared `SectionTabs` — each
// tab a REAL route. Adding a tab is one entry in `TABS`
// (the active rule matches the tab's href and everything under it). "MCP servers" owns
// `/admin/tools/mcp-servers` and everything under it (new, local/[id]/edit);
// "Environments" owns `/admin/tools/environments` and everything under it
// (its own Environments | Running sandboxes strip lives in
// `environments/layout.tsx`); "Services" owns `/admin/tools/services` and
// everything under it (new, [id]); "Built-in" owns `/admin/tools/built-in`.
const TABS = [
  { href: "/admin/tools/mcp-servers", label: "MCP servers" },
  { href: "/admin/tools/environments", label: "Environments" },
  { href: "/admin/tools/services", label: "Services" },
  { href: "/admin/tools/built-in", label: "Built-in" },
] as const;

function isActive(tab: SectionTab, pathname: string): boolean {
  return pathname === tab.href || pathname.startsWith(`${tab.href}/`);
}

export default function ToolsLayout({ children }: { children: React.ReactNode }) {
  return (
    <SectionTabs tabs={TABS} agentIdPrefix="tools-tab" isActive={isActive}>
      {children}
    </SectionTabs>
  );
}
