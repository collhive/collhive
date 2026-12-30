"use client";

import { BarChart2, ScrollText } from "lucide-react";
import { Suspense, useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { AdminActionsTab } from "./_components/AdminActionsTab";
import { ExplorerTab } from "./_components/ExplorerTab";
import { OAuthEventsTab } from "./_components/OAuthEventsTab";
import { ToolCallsTab } from "./_components/ToolCallsTab";

export default function AuditPage() {
  const [tab, setTab] = useState<"tool-calls" | "admin-actions" | "oauth-events" | "explorer">(
    "tool-calls"
  );

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <PageHeader title="Audit Log" description="All actions executed through CollHive." />

      <div
        data-scroll-x
        className="mb-6 flex max-w-full gap-1 overflow-x-auto rounded-none border p-1 sm:flex-wrap sm:overflow-visible"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
          borderColor: "var(--color-border-dark)",
          width: "fit-content",
        }}
      >
        {(
          [
            ["tool-calls", "Employee Tool Calls", ScrollText],
            ["admin-actions", "Admin Actions", ScrollText],
            ["oauth-events", "OAuth Events", ScrollText],
            ["explorer", "Explorer", BarChart2],
          ] as const
        ).map(([id, label, Icon]) => (
          <button
            type="button"
            key={id}
            onClick={() => setTab(id)}
            className="flex shrink-0 items-center gap-2 whitespace-nowrap rounded-none px-4 py-2 text-sm font-medium transition-colors"
            style={{
              background:
                tab === id
                  ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
                  : "transparent",
              color: tab === id ? "var(--color-accent-text)" : "var(--color-text-secondary)",
            }}
          >
            <Icon size={14} />
            {label}
          </button>
        ))}
      </div>

      {tab === "tool-calls" ? (
        <Suspense fallback={null}>
          <ToolCallsTab />
        </Suspense>
      ) : tab === "admin-actions" ? (
        <AdminActionsTab />
      ) : tab === "oauth-events" ? (
        <OAuthEventsTab />
      ) : (
        <ExplorerTab />
      )}
    </div>
  );
}
