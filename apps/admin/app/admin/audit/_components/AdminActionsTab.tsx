"use client";

import type { AdminActionResponse } from "@collhive/types";
import { ChevronDown, ChevronUp, Loader2, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { StatusBadge } from "@/app/admin/_components/StatusBadge";
import { useClient } from "@/lib/client";
import { UserAvatar } from "./UserAvatar";

export function AdminActionsTab() {
  const client = useClient();
  const [actions, setActions] = useState<AdminActionResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);

  useEffect(() => {
    client.admin
      .listAdminActions({ limit: 100 })
      .then(setActions)
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [client]);

  const filtered = actions.filter(
    (a) =>
      !search ||
      (a.admin_user_id ?? "").toLowerCase().includes(search.toLowerCase()) ||
      (a.admin_user_email ?? "").toLowerCase().includes(search.toLowerCase()) ||
      (a.admin_user_display_name ?? "").toLowerCase().includes(search.toLowerCase()) ||
      a.action_type.toLowerCase().includes(search.toLowerCase())
  );

  return (
    <div className="flex flex-col gap-4">
      <div
        className="flex items-center gap-2 rounded-none border px-4 py-2.5"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
          borderColor: "var(--color-border-dark)",
        }}
      >
        <Search size={15} style={{ color: "var(--color-text-muted)" }} />
        <input
          type="text"
          placeholder="Search by admin, action type…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="flex-1 bg-transparent text-sm text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]"
        />
      </div>

      {loading ? (
        <div className="flex h-40 items-center justify-center">
          <Loader2
            size={22}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        </div>
      ) : filtered.length === 0 ? (
        <p className="py-8 text-center text-sm" style={{ color: "var(--color-text-muted)" }}>
          No admin actions yet.
        </p>
      ) : (
        <table className="w-full">
          <thead>
            <tr style={{ borderBottom: "1px solid var(--color-border-dark)" }}>
              {["Time", "Admin", "Action Type", "Resolution", "Target Tables", ""].map((h) => (
                <th
                  key={h}
                  className="pb-3 text-left text-xs font-semibold uppercase tracking-wider"
                  style={{ color: "var(--color-text-secondary)", padding: "0 16px 12px" }}
                >
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {filtered.map((a) => (
              <>
                <tr
                  key={a.id}
                  className="cursor-pointer transition-colors"
                  style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                  onClick={() => setExpanded((prev) => (prev === a.id ? null : a.id))}
                >
                  <td
                    className="px-4 py-3 font-mono text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {new Date(a.timestamp).toLocaleTimeString()}
                  </td>
                  <td className="px-4 py-3">
                    {a.admin_user_id === null || a.admin_user_id === undefined ? (
                      // A row CollHive wrote itself (an automatic publish): no admin behind it.
                      <span
                        className="text-sm text-[var(--color-text-primary)]"
                        data-testid="audit-system-actor"
                      >
                        {a.admin_user_display_name ?? "CollHive (automatic)"}
                      </span>
                    ) : (
                      <div className="flex items-center gap-2">
                        <UserAvatar
                          userId={a.admin_user_id}
                          displayName={a.admin_user_display_name}
                          email={a.admin_user_email}
                        />
                        <div className="flex flex-col">
                          <span className="text-sm text-[var(--color-text-primary)]">
                            {a.admin_user_display_name ?? a.admin_user_email ?? a.admin_user_id}
                          </span>
                          {(a.admin_user_display_name ?? a.admin_user_email) && (
                            <span
                              className="font-mono text-xs"
                              style={{ color: "var(--color-text-muted)" }}
                              title={a.admin_user_id}
                            >
                              {a.admin_user_id.slice(0, 8)}…
                            </span>
                          )}
                        </div>
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className="rounded-none border px-2.5 py-0.5 font-mono text-xs"
                      style={{
                        borderColor: "var(--color-border-dark)",
                        color: "var(--color-text-secondary)",
                      }}
                    >
                      {a.action_type}
                    </span>
                  </td>
                  <td className="px-4 py-3">
                    <StatusBadge status={a.status ?? "pending"} />
                  </td>
                  <td
                    className="px-4 py-3 text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {a.tables_written?.join(", ") ?? "—"}
                  </td>
                  <td className="px-4 py-3" style={{ color: "var(--color-text-muted)" }}>
                    {expanded === a.id ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
                  </td>
                </tr>
                {expanded === a.id && (
                  <tr
                    key={`${a.id}-detail`}
                    style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                  >
                    <td colSpan={6} className="px-4 py-4">
                      <div className="grid grid-cols-2 gap-4">
                        <div
                          className="rounded-none border p-4"
                          style={{
                            background:
                              "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                            borderColor: "var(--color-border-dark)",
                          }}
                        >
                          <p
                            className="mb-2 text-xs font-semibold uppercase tracking-wider"
                            style={{ color: "var(--color-text-muted)" }}
                          >
                            Draft Payload
                          </p>
                          <pre
                            className="overflow-x-auto text-xs leading-relaxed"
                            style={{
                              color: "var(--color-text-secondary)",
                              fontFamily: "JetBrains Mono, monospace",
                            }}
                          >
                            {JSON.stringify(a.draft_payload, null, 2)}
                          </pre>
                        </div>
                        <div
                          className="rounded-none border p-4"
                          style={{
                            background:
                              "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                            borderColor: "var(--color-border-dark)",
                          }}
                        >
                          <p
                            className="mb-2 text-xs font-semibold uppercase tracking-wider"
                            style={{ color: "var(--color-text-muted)" }}
                          >
                            Confirmed Payload
                          </p>
                          <pre
                            className="overflow-x-auto text-xs leading-relaxed"
                            style={{
                              color: "var(--color-text-secondary)",
                              fontFamily: "JetBrains Mono, monospace",
                            }}
                          >
                            {JSON.stringify(a.agent_actions, null, 2)}
                          </pre>
                        </div>
                      </div>
                    </td>
                  </tr>
                )}
              </>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
