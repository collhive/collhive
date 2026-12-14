"use client";

import { copyText } from "@collhive/chat-ui";
import type { McpServerManifest } from "@collhive/types";
import { ChevronDown, ChevronRight, Loader2 } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";

/**
 * The "View raw JSON" disclosure under the "View tools" panel's list
 * Closed by default; opening it fetches the manifest as
 * stored (`GET /api/admin/tools/mcp-servers/{id}/manifest`) — never before, and
 * afresh on every open, so it follows a refresh made meanwhile. Shows it
 * pretty-printed in a scrollable monospace block with a Copy button, its
 * own loading and error states, and "No manifest stored" when null.
 */
export function McpServerRawManifest({
  serverId,
  refreshedAt,
}: {
  serverId: string;
  /** The row's manifest refresh time: while open, a change refetches. */
  refreshedAt?: string | null;
}) {
  const client = useClient();
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [data, setData] = useState<McpServerManifest | null>(null);
  const [copied, setCopied] = useState(false);
  const regionId = useId();
  // The latest fetch wins: a close-and-reopen while one is in flight must
  // not let the older response land on top of the newer one.
  const fetchSeq = useRef(0);
  const copiedTimeout = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    return () => {
      if (copiedTimeout.current) clearTimeout(copiedTimeout.current);
    };
  }, []);

  const fetchManifest = useCallback(async () => {
    const seq = ++fetchSeq.current;
    setLoading(true);
    setError(null);
    try {
      const result = await client.admin.getMcpServerManifest(serverId);
      if (seq === fetchSeq.current) setData(result);
    } catch (e) {
      if (seq === fetchSeq.current) {
        setError(e instanceof Error ? e.message : "Failed to load the manifest");
      }
    } finally {
      if (seq === fetchSeq.current) setLoading(false);
    }
  }, [client, serverId]);

  // While open, follow the row: a refresh that changed the stored manifest
  // (from the panel, the row menu, or the page catching up with the
  // background refresher) refetches, so the block never shows the old one.
  // A closed block does nothing — it fetches when next opened.
  const openRef = useRef(open);
  openRef.current = open;
  const lastRefreshedAt = useRef(refreshedAt);
  useEffect(() => {
    if (lastRefreshedAt.current === refreshedAt) return;
    lastRefreshedAt.current = refreshedAt;
    if (openRef.current) fetchManifest().catch(() => {});
  }, [refreshedAt, fetchManifest]);

  function toggle() {
    const next = !open;
    setOpen(next);
    setCopied(false);
    if (next) {
      setData(null);
      fetchManifest().catch(() => {});
    }
  }

  // Any JSON value, as stored — a malformed upstream result is shown as is.
  const pretty = data && data.manifest != null ? JSON.stringify(data.manifest, null, 2) : null;

  async function copy() {
    if (!pretty) return;
    const ok = await copyText(pretty);
    if (!ok) return;
    setCopied(true);
    if (copiedTimeout.current) clearTimeout(copiedTimeout.current);
    copiedTimeout.current = setTimeout(() => setCopied(false), 2000);
  }

  return (
    <div className="px-4 py-3">
      <button
        type="button"
        aria-expanded={open}
        // Only while open: the region is unmounted when closed, and
        // aria-controls must name an element that exists.
        aria-controls={open ? regionId : undefined}
        data-agent-id={`btn-view-raw-manifest-${serverId}`}
        onClick={toggle}
        className="inline-flex items-center gap-1 rounded-none text-xs font-semibold transition-opacity hover:opacity-80"
        style={{ color: "var(--color-text-secondary)" }}
      >
        {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
        View raw JSON
      </button>
      {open && (
        <div id={regionId} className="mt-2">
          {loading ? (
            <div
              className="flex items-center gap-2 text-xs"
              style={{ color: "var(--color-text-muted)" }}
            >
              <Loader2 size={12} className="animate-spin" /> Loading manifest…
            </div>
          ) : error ? (
            <div className="flex items-center gap-3 text-xs">
              <span role="alert" style={{ color: "var(--color-error)" }}>
                {error}
              </span>
              <Btn variant="ghost" size="sm" onClick={() => fetchManifest().catch(() => {})}>
                Retry
              </Btn>
            </div>
          ) : !pretty ? (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              No manifest stored
            </p>
          ) : (
            <div className="flex flex-col gap-2">
              <div className="flex justify-end">
                <Btn
                  variant="secondary"
                  size="sm"
                  data-agent-id={`btn-copy-raw-manifest-${serverId}`}
                  onClick={() => copy().catch(() => {})}
                >
                  {copied ? "Copied" : "Copy"}
                </Btn>
              </div>
              <pre
                data-agent-id={`raw-manifest-${serverId}`}
                className="max-h-96 overflow-auto rounded-none p-3 font-mono text-xs"
                style={{
                  background: "var(--color-surface-elevated)",
                  color: "var(--color-text-secondary)",
                }}
              >
                {pretty}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
