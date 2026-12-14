"use client";

import type { McpServerResponse, ToolOut } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { useClient } from "@/lib/client";
import { formatManifestDate, toolCountLabel } from "./formatManifestDate";
import { McpServerRawManifest } from "./McpServerRawManifest";
import { McpServerToolRow } from "./McpServerToolRow";

/**
 * "View tools": what an MCP server publishes, in an inline
 * panel under its row — for every kind (native, local, wrapper), from the
 * same `GET /api/admin/tools/mcp-servers/{id}/tools` the skill editor reads.
 *
 * Header: the tool count; for a native server also its last refresh time
 * and a "Refresh Manifest" button, which runs the page's own refresh (so
 * the row's Manifest column, "Refreshed just now" pill and the removed-
 * tools warning all behave exactly as from the row menu) and then reloads
 * this list. Body: one `McpServerToolRow` per tool, then the "View raw
 * JSON" disclosure (`McpServerRawManifest`).
 *
 * The list reloads whenever the row's refresh time or count changes (a
 * refresh from the row menu, or the page catching up with the background
 * refresher), and after the panel's own Refresh whether it succeeded or
 * not. The header's count is always the loaded list's length. "No manifest
 * yet." (with the same Refresh button) only when the row says never
 * fetched AND the loaded list is empty — a stale row never hides tools.
 */
export function McpServerToolsPanel({
  server,
  onClose,
  onRefresh,
  refreshing,
}: {
  /** A server row — or, from the Environments page, an environment (its id IS its server's id). */
  server: Pick<McpServerResponse, "id" | "display_name"> &
    Partial<Pick<McpServerResponse, "kind" | "manifest_refreshed_at" | "tool_count">>;
  onClose: () => void;
  /** The page's own Refresh Manifest for this server; native rows only. */
  /** Resolves true when the page's row was updated (its refresh time
   * changed, so the row-change effect reloads this list). */
  onRefresh?: () => Promise<boolean>;
  refreshing?: boolean;
}) {
  const client = useClient();
  const [tools, setTools] = useState<ToolOut[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const loadSeq = useRef(0);

  const loadTools = useCallback(async () => {
    const seq = ++loadSeq.current;
    setError(null);
    // A reload keeps the list already on screen until the new one arrives —
    // tools the panel has loaded are never hidden behind a spinner.
    try {
      const result = await client.admin.listMcpServerTools(server.id);
      if (seq === loadSeq.current) setTools(result);
    } catch (e) {
      if (seq === loadSeq.current) {
        setError(e instanceof Error ? e.message : "Failed to load tools");
      }
    }
  }, [client, server.id]);

  // Reload whenever the row says the manifest changed — a Refresh Manifest
  // from the row menu, or the page's list catching up with a background
  // refresh — not only through this panel's own button.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the row's refresh time and count are read only as reload triggers
  useEffect(() => {
    loadTools().catch(() => {});
  }, [loadTools, server.manifest_refreshed_at, server.tool_count]);

  const isNative = server.kind === "native_mcp";
  // Only when BOTH agree: the row says never fetched AND the list loaded
  // empty. The page's row can be stale; the loaded list is what is shown,
  // and its length is the header's count.
  const neverFetched =
    isNative && server.tool_count == null && tools !== null && tools.length === 0;
  const loading = tools === null && error === null;

  async function refresh() {
    if (!onRefresh) return;
    setRefreshError(null);
    let rowUpdated = false;
    try {
      rowUpdated = await onRefresh();
    } catch (e) {
      setRefreshError(e instanceof Error ? e.message : "Refresh failed");
    }
    // A refresh that updated the row is reloaded by the row-change effect
    // above — one tools request per refresh. Otherwise (the refresh failed,
    // possibly after writing, or the page's own list reload failed) reload
    // here, so the list still shows what is stored.
    if (!rowUpdated) await loadTools();
  }

  const refreshButton = isNative && onRefresh && (
    <Btn
      variant="secondary"
      size="sm"
      data-agent-id={`btn-panel-refresh-manifest-${server.id}`}
      disabled={refreshing}
      onClick={() => refresh().catch(() => {})}
    >
      {refreshing ? "Refreshing…" : "Refresh Manifest"}
    </Btn>
  );

  return (
    <InlinePanel
      title={`Tools — ${server.display_name}`}
      onClose={onClose}
      contentReady={!loading || Boolean(refreshButton)}
    >
      <div data-agent-id={`mcp-tools-panel-${server.id}`} className="flex flex-col gap-3">
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-baseline gap-2 text-xs">
            {tools && !neverFetched && (
              <span className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
                {toolCountLabel(tools.length)}
              </span>
            )}
            {isNative && !neverFetched && server.manifest_refreshed_at && (
              <span style={{ color: "var(--color-text-muted)" }}>
                Last refreshed {formatManifestDate(server.manifest_refreshed_at)}
              </span>
            )}
          </div>
          {refreshButton}
        </div>

        {refreshError && (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {refreshError}
          </p>
        )}

        {loading ? (
          <div
            className="flex items-center gap-2 text-xs"
            style={{ color: "var(--color-text-muted)" }}
          >
            <Loader2 size={14} className="animate-spin" /> Loading tools…
          </div>
        ) : error ? (
          <div className="flex items-center gap-3 text-xs">
            <span role="alert" style={{ color: "var(--color-error)" }}>
              {error}
            </span>
            <Btn variant="ghost" size="sm" onClick={() => loadTools().catch(() => {})}>
              Retry
            </Btn>
          </div>
        ) : neverFetched ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            No manifest yet.
          </p>
        ) : tools && tools.length === 0 ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            This server publishes no tools.
          </p>
        ) : (
          <ul
            aria-label={`Tools on ${server.display_name}`}
            style={{ border: "1px solid var(--color-border-dark)" }}
          >
            {(tools ?? []).map((tool) => (
              <McpServerToolRow key={tool.name} serverId={server.id} tool={tool} />
            ))}
          </ul>
        )}

        {!loading && !error && (
          <div style={{ borderTop: "1px solid var(--color-border-dark)" }}>
            <McpServerRawManifest serverId={server.id} refreshedAt={server.manifest_refreshed_at} />
          </div>
        )}
      </div>
    </InlinePanel>
  );
}
