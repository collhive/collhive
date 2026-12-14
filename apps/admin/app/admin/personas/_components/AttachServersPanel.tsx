"use client";

import type { PersonaAttachableServer, PersonaServerItem } from "@collhive/types";
import { Loader2, Search } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { AttachableServerRow, type ServerRowModel } from "./AttachableServerRow";

function attachedRow(s: PersonaServerItem): ServerRowModel {
  return {
    id: s.mcp_server_id,
    displayName: s.display_name,
    kind: s.kind,
    credentialScope: s.credential_scope,
    enabled: s.enabled,
    manifestToolNames: s.manifest_tool_names,
    attached: true,
    toolNames: s.tool_names ?? null,
    effectiveToolNames: s.effective_tool_names,
  };
}

function availableRow(s: PersonaAttachableServer): ServerRowModel {
  return {
    id: s.mcp_server_id,
    displayName: s.display_name,
    kind: s.kind,
    credentialScope: s.credential_scope,
    enabled: true,
    manifestToolNames: s.tool_names,
    attached: false,
    toolNames: null,
    effectiveToolNames: [],
  };
}

function matches(row: ServerRowModel, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (row.displayName.toLowerCase().includes(q)) return true;
  return row.manifestToolNames.some((t) => t.toLowerCase().includes(q));
}

/**
 * "Servers & tools" `InlinePanel` content, under a persona's row on
 * `/admin/personas` — the same inline-panel
 * pattern as `AttachSkillsPanel`. Attached servers first, then every
 * enabled server not yet attached; one search box filters both by server
 * name or tool name. "Attach" attaches every tool, following the server's
 * manifest (`tool_names: null`, the default) — except the built-in server,
 * which saves the explicit list of its current tools; "Choose tools" opens a
 * checklist that stores an explicit list. Each change is saved at once
 * (`PUT`/`DELETE /api/admin/personas/{id}/servers/{server_id}`) and
 * reported through `onChanged` so the table's server count refreshes.
 *
 * An attachment is a live grant: every user connected to
 * the persona may have these tools called on their behalf in chat,
 * narrowed only by their security profile.
 */
export function AttachServersPanel({
  personaId,
  onChanged,
  onCancel,
}: {
  personaId: string;
  /** Called after every saved change — refreshes the table's counts. */
  onChanged: () => void;
  /** The footer's own "Done" — dismisses the panel. */
  onCancel: () => void;
}) {
  const client = useClient();
  const [attached, setAttached] = useState<PersonaServerItem[]>([]);
  const [available, setAvailable] = useState<PersonaAttachableServer[]>([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const fetchBoth = useCallback(
    () =>
      Promise.all([
        client.admin.listPersonaServers(personaId),
        client.admin.listAttachableServers(personaId),
      ]),
    [client, personaId]
  );

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    fetchBoth()
      .then(([a, b]) => {
        if (cancelled) return;
        setAttached(a);
        setAvailable(b);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : "Failed to load servers");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [fetchBoth]);

  const rows = useMemo(
    () =>
      [...attached.map(attachedRow), ...available.map(availableRow)].filter((r) =>
        matches(r, query)
      ),
    [attached, available, query]
  );

  async function run(serverId: string, change: () => Promise<unknown>, failure: string) {
    setBusyId(serverId);
    setError(null);
    try {
      await change();
      const [a, b] = await fetchBoth();
      setAttached(a);
      setAvailable(b);
      setExpandedId(null);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : failure);
    } finally {
      setBusyId(null);
    }
  }

  const setTools = (serverId: string, toolNames: string[] | null) =>
    run(
      serverId,
      () => client.admin.setPersonaServer(personaId, serverId, { tool_names: toolNames }),
      "Failed to attach the server"
    );

  const detach = (serverId: string) =>
    run(
      serverId,
      () => client.admin.detachPersonaServer(personaId, serverId),
      "Failed to detach the server"
    );

  return (
    <div>
      <p
        className="mb-3 text-xs"
        data-testid="attach-servers-help"
        style={{ color: "var(--color-text-muted)" }}
      >
        The tools this persona works with. Attach adds every tool the server publishes, now and
        later; Choose tools picks a fixed set or follows the server. The persona's chat runs with
        the tools attached here.
      </p>
      <div
        className="mb-3 flex items-center gap-2 px-3 py-2 text-sm"
        style={{
          background: "var(--color-surface)",
          border: "1px solid var(--color-border-dark)",
          color: "var(--color-text-muted)",
        }}
      >
        <Search size={14} />
        <input
          data-agent-id="attach-servers-search"
          aria-label="Search servers or tools"
          className="w-full bg-transparent text-[var(--color-text-primary)] outline-none placeholder:text-inherit"
          placeholder="Search by server or tool…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          // biome-ignore lint/a11y/noAutofocus: this input is InlinePanel's own initial-focus target
          autoFocus
        />
      </div>

      <div
        className="max-h-96 overflow-y-auto"
        style={{ border: "1px solid var(--color-border-dark)" }}
      >
        {loading ? (
          <div className="flex h-20 items-center justify-center">
            <Loader2
              size={18}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
            />
          </div>
        ) : rows.length === 0 ? (
          <p className="p-4 text-sm" style={{ color: "var(--color-text-muted)" }}>
            No servers match.
          </p>
        ) : (
          rows.map((row) => (
            <AttachableServerRow
              key={row.id}
              row={row}
              expanded={expandedId === row.id}
              busy={busyId === row.id}
              onToggleExpanded={() => setExpandedId((prev) => (prev === row.id ? null : row.id))}
              onAttachAll={() =>
                setTools(row.id, row.kind === "builtin" ? row.manifestToolNames : null)
              }
              onSaveTools={(names) => setTools(row.id, names)}
              onDetach={() => detach(row.id)}
            />
          ))
        )}
      </div>

      {error && (
        <p className="mt-3 text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      <div className="mt-3 flex items-center gap-2.5">
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {attached.length} attached
        </span>
        <span className="flex-1" />
        <Btn variant="ghost" size="sm" onClick={onCancel}>
          Done
        </Btn>
      </div>
    </div>
  );
}
