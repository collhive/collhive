"use client";

import { Loader2 } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import { ServerToolChecklist } from "./ServerToolChecklist";

/** One server as the "Servers & tools" panel shows it — attached or not. */
export interface ServerRowModel {
  id: string;
  displayName: string;
  kind: string;
  credentialScope: string;
  /** The server's own flag — a disabled server may stay attached. */
  enabled: boolean;
  /** The server's CURRENT manifest, sorted. */
  manifestToolNames: string[];
  attached: boolean;
  /** Stored attachment: null = all tools, following the manifest. */
  toolNames: string[] | null;
  /** What the attachment reaches today (a list ∩ the manifest). */
  effectiveToolNames: string[];
}

const KIND_LABEL: Record<string, string> = {
  native_mcp: "MCP",
  wrapper: "API wrapper",
  local: "Local",
  // An execution environment (its tools run in a sandbox).
  environment: "Environment",
  // The built-in tools (they run inside the product).
  builtin: "Built-in",
  // A service (admin-written tool functions run in a sandbox).
  service: "Service",
};

function toolWord(n: number): string {
  return `${n} tool${n === 1 ? "" : "s"}`;
}

/** "All tools — follows the server's manifest" / "k of N tools" for an
 * attached row; the manifest size for an unattached one. */
function statusLine(row: ServerRowModel): string {
  const total = row.manifestToolNames.length;
  const kind = KIND_LABEL[row.kind] ?? row.kind;
  if (!row.attached) return `${kind} · ${toolWord(total)}`;
  if (row.toolNames === null && row.kind !== "builtin") {
    return `${kind} · All tools — follows the server's manifest (all ${toolWord(total)})`;
  }
  // A built-in attachment is always an explicit list.
  const reached = row.toolNames === null ? total : row.effectiveToolNames.length;
  return `${kind} · ${reached} of ${toolWord(total)}`;
}

/**
 * One row of the "Servers & tools" `InlinePanel`, the server-side twin of `AttachableSkillRow`: an unattached
 * server offers "Attach" (every tool, following the manifest — the
 * default) and "Choose tools"; an attached one shows "all N tools" or
 * "k of N", "Choose tools" to narrow or widen it, and Detach. A per-user
 * server carries its scope badge (each employee's own credential decides
 * what it can see); a disabled server stays attached but is
 * marked.
 */
export function AttachableServerRow({
  row,
  expanded,
  busy,
  onToggleExpanded,
  onAttachAll,
  onSaveTools,
  onDetach,
}: {
  row: ServerRowModel;
  expanded: boolean;
  busy: boolean;
  onToggleExpanded: () => void;
  onAttachAll: () => void;
  onSaveTools: (toolNames: string[] | null) => void;
  onDetach: () => void;
}) {
  // A built-in server is never attached "following the manifest": a tool
  // added later appears unticked (decision 2026-10-21).
  const following = row.attached && row.toolNames === null && row.kind !== "builtin";
  // A following attachment opens with the switch ON and the whole manifest
  // ticked, ready for when it is switched OFF.
  const initialSelected =
    row.attached && row.toolNames !== null ? row.effectiveToolNames : row.manifestToolNames;
  return (
    <div
      data-agent-id={`attachable-server-row-${row.id}`}
      style={{
        borderBottom: "1px solid var(--color-border-dark)",
        background: row.attached
          ? "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)"
          : "transparent",
      }}
    >
      <div className="flex w-full items-center gap-3 px-4 py-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 text-sm text-[var(--color-text-primary)]">
            <span className="truncate">{row.displayName}</span>
            {row.kind === "environment" && (
              <span data-testid={`server-environment-badge-${row.id}`}>
                <Pill variant="accent-outline">Environment</Pill>
              </span>
            )}
            {row.kind === "builtin" && (
              <span data-testid={`server-builtin-badge-${row.id}`}>
                <Pill variant="accent-outline">Built-in</Pill>
              </span>
            )}
            {row.credentialScope === "per_user" && <Pill variant="accent-outline">Per-user</Pill>}
            {following && (
              <span data-testid={`server-follows-badge-${row.id}`}>
                <Pill variant="accent-outline">Follows server</Pill>
              </span>
            )}
            {!row.enabled && <Pill variant="muted">Disabled</Pill>}
          </div>
          <div
            className="mt-0.5 truncate text-[11px]"
            data-testid={`server-status-${row.id}`}
            style={{ color: "var(--color-text-muted)" }}
          >
            {statusLine(row)}
          </div>
        </div>
        <Btn
          variant="ghost"
          size="sm"
          aria-expanded={expanded}
          data-agent-id={`btn-choose-tools-${row.id}`}
          onClick={onToggleExpanded}
          disabled={busy}
        >
          Choose tools
        </Btn>
        {row.attached ? (
          <Btn
            variant="ghost"
            size="sm"
            data-agent-id={`btn-detach-server-${row.id}`}
            onClick={onDetach}
            disabled={busy}
          >
            {busy ? <Loader2 size={12} className="animate-spin" /> : "Detach"}
          </Btn>
        ) : (
          <Btn
            variant="secondary"
            size="sm"
            data-agent-id={`btn-attach-server-${row.id}`}
            onClick={onAttachAll}
            disabled={busy}
          >
            {busy ? <Loader2 size={12} className="animate-spin" /> : "Attach"}
          </Btn>
        )}
      </div>
      {expanded && (
        <ServerToolChecklist
          serverId={row.id}
          manifestToolNames={row.manifestToolNames}
          explicitOnly={row.kind === "builtin"}
          isEnvironment={row.kind === "environment"}
          initiallyFollowing={following}
          initialSelected={initialSelected}
          saving={busy}
          onSave={onSaveTools}
          onCancel={onToggleExpanded}
        />
      )}
    </div>
  );
}
