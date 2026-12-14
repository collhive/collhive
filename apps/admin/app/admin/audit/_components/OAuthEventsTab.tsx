"use client";

import type { OauthEventResponse, OauthEventType } from "@collhive/types";
import { ChevronDown, ChevronUp, Loader2, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { UserAvatar } from "./UserAvatar";

const EVENT_LABELS: Record<OauthEventType, string> = {
  consent_initial: "Consent granted",
  consent_renewal: "Token renewed",
  consent_scope_expansion: "Scope expanded",
  consent_declined: "Consent declined",
  token_disconnected: "Disconnected",
  token_refresh_failed: "Refresh failed",
  oauth_missing_scope_observed: "Missing scope",
  // Someone other than the user who started a consent claimed it.
  consent_claim_refused: "Claim refused",
};

const EVENT_COLORS: Record<OauthEventType, string> = {
  consent_initial: "var(--color-success)",
  consent_renewal: "var(--color-success)",
  consent_scope_expansion: "var(--color-accent-text)",
  consent_declined: "var(--color-error)",
  token_disconnected: "var(--color-text-secondary)",
  token_refresh_failed: "var(--color-error)",
  oauth_missing_scope_observed: "var(--color-attention)",
  consent_claim_refused: "var(--color-error)",
};

export function OAuthEventsTab() {
  const client = useClient();
  const [events, setEvents] = useState<OauthEventResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);

  useEffect(() => {
    client.admin
      .listOauthEvents({ limit: 100 })
      .then(setEvents)
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [client]);

  const filtered = events.filter(
    (e) =>
      !search ||
      e.user_id.toLowerCase().includes(search.toLowerCase()) ||
      (e.user_email ?? "").toLowerCase().includes(search.toLowerCase()) ||
      (e.user_display_name ?? "").toLowerCase().includes(search.toLowerCase()) ||
      e.mcp_server_name.toLowerCase().includes(search.toLowerCase()) ||
      e.event_type.includes(search.toLowerCase())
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
          placeholder="Search by user, server, or event type…"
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
          No OAuth events found.
        </p>
      ) : (
        <table className="w-full">
          <thead>
            <tr style={{ borderBottom: "1px solid var(--color-border-dark)" }}>
              {["Time", "User", "Server", "Event", ""].map((h) => (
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
            {filtered.map((e) => (
              <>
                <tr
                  key={e.id}
                  className="cursor-pointer transition-colors"
                  style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                  onClick={() => setExpanded((prev) => (prev === e.id ? null : e.id))}
                >
                  <td
                    className="px-4 py-3 font-mono text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {new Date(e.timestamp).toLocaleTimeString()}
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex items-center gap-2">
                      <UserAvatar
                        userId={e.user_id}
                        displayName={e.user_display_name}
                        email={e.user_email}
                      />
                      <div className="flex flex-col">
                        <span className="text-sm text-[var(--color-text-primary)]">
                          {e.user_display_name ?? e.user_email ?? `${e.user_id.slice(0, 8)}…`}
                        </span>
                        {(e.user_display_name ?? e.user_email) && (
                          <span
                            className="font-mono text-xs"
                            style={{ color: "var(--color-text-muted)" }}
                            title={e.user_id}
                          >
                            {e.user_id.slice(0, 8)}…
                          </span>
                        )}
                      </div>
                    </div>
                  </td>
                  <td
                    className="px-4 py-3 text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {e.mcp_server_name}
                    {e.mcp_server_id === null && (
                      <span className="ml-1.5 italic" style={{ color: "var(--color-text-muted)" }}>
                        (deleted)
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className="rounded-none px-2.5 py-0.5 text-xs font-medium"
                      style={{
                        background: `${EVENT_COLORS[e.event_type]}22`,
                        color: EVENT_COLORS[e.event_type],
                      }}
                    >
                      {EVENT_LABELS[e.event_type]}
                    </span>
                  </td>
                  <td className="px-4 py-3" style={{ color: "var(--color-text-muted)" }}>
                    {expanded === e.id ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
                  </td>
                </tr>
                {expanded === e.id && (
                  <tr
                    key={`${e.id}-detail`}
                    style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                  >
                    <td colSpan={5} className="px-4 py-4">
                      <div
                        className="rounded-none border p-4"
                        style={{
                          background:
                            "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                          borderColor: "var(--color-border-dark)",
                        }}
                      >
                        {e.event_type === "oauth_missing_scope_observed" && e.payload && (
                          <div
                            className="mb-4 rounded-none border px-3 py-2.5"
                            style={{
                              background:
                                "color-mix(in srgb, var(--color-attention) 8%, transparent)",
                              borderColor:
                                "color-mix(in srgb, var(--color-attention) 30%, transparent)",
                            }}
                          >
                            <p
                              className="mb-1 text-xs font-semibold"
                              style={{ color: "var(--color-attention)" }}
                            >
                              Missing scopes detected on tool{" "}
                              <code>{String(e.payload.tool_name ?? "")}</code>
                            </p>
                            {Array.isArray(e.payload.missing_scopes) &&
                            e.payload.missing_scopes.length > 0 ? (
                              <p
                                className="font-mono text-xs"
                                style={{ color: "var(--color-attention-soft)" }}
                              >
                                {(e.payload.missing_scopes as string[]).join("  ")}
                              </p>
                            ) : (
                              <p
                                className="text-xs italic"
                                style={{ color: "var(--color-text-muted)" }}
                              >
                                Scope names could not be parsed from IdP response.
                              </p>
                            )}
                            {e.mcp_server_id !== null && (
                              <a
                                href={`/admin/tools/mcp-servers?server=${e.mcp_server_id}`}
                                className="mt-1.5 block text-xs underline"
                                style={{ color: "var(--color-accent-text)" }}
                              >
                                Review scope configuration →
                              </a>
                            )}
                          </div>
                        )}
                        <p
                          className="mb-2 text-xs font-semibold uppercase tracking-wider"
                          style={{ color: "var(--color-text-muted)" }}
                        >
                          Event Details
                        </p>
                        <pre
                          className="overflow-x-auto text-xs leading-relaxed"
                          style={{
                            color: "var(--color-text-secondary)",
                            fontFamily: "JetBrains Mono, monospace",
                          }}
                        >
                          {JSON.stringify(e, null, 2)}
                        </pre>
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
