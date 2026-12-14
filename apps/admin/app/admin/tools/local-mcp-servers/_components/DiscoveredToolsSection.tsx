"use client";

import type { LocalMcpServerResponse } from "@collhive/types";
import { ArrowUpCircle, CheckCircle2, Loader2, Plus } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";

function humanizeDate(iso: string): string {
  const d = new Date(iso);
  const now = Date.now();
  const diffMs = now - d.getTime();
  const diffMin = Math.floor(diffMs / 60_000);
  if (diffMin < 1) return "just now";
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffH = Math.floor(diffMin / 60);
  if (diffH < 24) return `${diffH}h ago`;
  const diffD = Math.floor(diffH / 24);
  if (diffD < 30) return `${diffD}d ago`;
  return d.toLocaleDateString();
}

function getToolNames(manifest: { [key: string]: unknown } | null | undefined): string[] {
  if (!manifest) return [];
  const tools = manifest.tools;
  if (!Array.isArray(tools)) return [];
  return tools
    .map((t) => (t && typeof t === "object" && "name" in t ? String(t.name) : null))
    .filter((n): n is string => n !== null);
}

function isDeclaredEmpty(declared: { [key: string]: unknown }): boolean {
  const tools = declared.tools;
  if (!Array.isArray(tools)) return Object.keys(declared).length === 0;
  return tools.length === 0;
}

export function DiscoveredToolsSection({
  server,
  onPromoted,
}: {
  server: LocalMcpServerResponse;
  onPromoted: (updated: LocalMcpServerResponse) => void;
}) {
  const client = useClient();
  const [promoting, setPromoting] = useState(false);
  const [promoted, setPromoted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmVisible, setConfirmVisible] = useState(false);

  const discovered = server.discovered_manifest ?? null;
  if (!discovered) return null;

  const discoveredTools = getToolNames(discovered);
  const declaredTools = getToolNames(server.declared_manifest);
  const declaredSet = new Set(declaredTools);
  const newTools = discoveredTools.filter((n) => !declaredSet.has(n));
  const alreadyDeclared = discoveredTools.filter((n) => declaredSet.has(n));
  const emptyDeclared = isDeclaredEmpty(server.declared_manifest);

  async function doPromote() {
    setConfirmVisible(false);
    setPromoting(true);
    setError(null);
    try {
      const updated = await client.admin.promoteLocalMcpServerDiscovered(server.id);
      setPromoted(true);
      onPromoted(updated);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to promote");
    } finally {
      setPromoting(false);
    }
  }

  return (
    <div
      className="mt-4 rounded-none border p-4"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: emptyDeclared ? "var(--color-warm-authority)" : "var(--color-border-dark)",
      }}
    >
      {/* Header */}
      <div className="mb-3 flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <p
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Discovered tools (from relay)
          </p>
          <span
            className="rounded-none px-2 py-0.5 text-xs font-semibold"
            style={{
              background: "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)",
              color: "var(--color-accent-text)",
            }}
          >
            {discoveredTools.length}
          </span>
          {server.discovered_at && (
            <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              · {humanizeDate(server.discovered_at)}
            </span>
          )}
        </div>

        {!promoted && (
          <div className="flex items-center gap-2">
            {confirmVisible ? (
              <>
                <span className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
                  Overwrite declared manifest?
                </span>
                <Btn variant="ghost" onClick={() => setConfirmVisible(false)} disabled={promoting}>
                  Cancel
                </Btn>
                <Btn onClick={doPromote} disabled={promoting}>
                  {promoting ? (
                    <Loader2 size={13} className="animate-spin" />
                  ) : (
                    <ArrowUpCircle size={13} />
                  )}{" "}
                  Confirm
                </Btn>
              </>
            ) : (
              <Btn onClick={() => setConfirmVisible(true)} disabled={promoting}>
                <ArrowUpCircle size={13} /> Promote
              </Btn>
            )}
          </div>
        )}

        {promoted && (
          <div
            className="flex items-center gap-1.5 text-xs"
            style={{ color: "var(--color-success)" }}
          >
            <CheckCircle2 size={14} /> Promoted
          </div>
        )}
      </div>

      {/* Empty-declared hint */}
      {emptyDeclared && !promoted && (
        <div
          className="mb-3 rounded-none px-3 py-2 text-xs"
          style={{
            background: "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)",
            color: "var(--color-accent-text)",
            border: "1px solid color-mix(in srgb, var(--color-warm-authority) 20%, transparent)",
          }}
        >
          Tools were discovered from the relay — Promote to start using them.
        </div>
      )}

      {/* Comparison summary */}
      <div className="mb-3 flex gap-4 text-xs" style={{ color: "var(--color-text-secondary)" }}>
        <span>
          Declared:{" "}
          <strong className="text-[var(--color-text-primary)]">{declaredTools.length}</strong>
        </span>
        <span>
          Discovered:{" "}
          <strong className="text-[var(--color-text-primary)]">{discoveredTools.length}</strong>
        </span>
        {newTools.length > 0 && (
          <span style={{ color: "var(--color-attention)" }}>+{newTools.length} new</span>
        )}
      </div>

      {/* Tool list */}
      {discoveredTools.length > 0 && (
        <ul className="space-y-1">
          {discoveredTools.map((name) => {
            const isNew = !declaredSet.has(name);
            return (
              <li key={name} className="flex items-center gap-2 text-xs">
                {isNew ? (
                  <Plus size={11} style={{ color: "var(--color-attention)", flexShrink: 0 }} />
                ) : (
                  <CheckCircle2
                    size={11}
                    style={{ color: "var(--color-success)", flexShrink: 0 }}
                  />
                )}
                <span
                  className="font-mono"
                  style={{
                    color: isNew ? "var(--color-attention)" : "var(--color-text-secondary)",
                  }}
                >
                  {name}
                </span>
                {isNew && (
                  <span
                    className="rounded-none px-1.5 py-0.5 text-xs"
                    style={{
                      background: "color-mix(in srgb, var(--color-attention) 12%, transparent)",
                      color: "var(--color-attention)",
                    }}
                  >
                    new
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {discoveredTools.length === 0 && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          No tools in the discovered manifest.
        </p>
      )}

      {error && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      {!emptyDeclared && alreadyDeclared.length > 0 && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          {alreadyDeclared.length === discoveredTools.length
            ? "All discovered tools are already declared."
            : `${alreadyDeclared.length} of ${discoveredTools.length} already declared.`}
        </p>
      )}
    </div>
  );
}
