"use client";

import type { DefinitionSourceResponse } from "@collhive/types";
import { Loader2, Plus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { useClient } from "@/lib/client";
import { sourceFetchSummary } from "@/lib/definitionSources";
import { definitionErrorText } from "@/lib/definitions";
import { DefinitionSourcePanel } from "./DefinitionSourcePanel";
import { SourceDefinitionsPanel } from "./SourceDefinitionsPanel";

/**
 * Admin -> System -> Definition sources: where "Start from a definition" gets
 * its catalogue. A source is a web address serving `index.json` and the definition files, with
 * an optional token. Nothing is fetched until an admin presses Refresh or opens Start from a
 * definition; the Definitions panel only reads what the last Refresh cached. Add and edit are an
 * inline panel; Delete asks to confirm in place.
 */
export function DefinitionSourcesTab() {
  const client = useClient();
  const [sources, setSources] = useState<DefinitionSourceResponse[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<DefinitionSourceResponse | "new" | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [viewing, setViewing] = useState<string | null>(null);
  const [rowError, setRowError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setSources(await client.admin.listDefinitionSources());
      setLoadError(null);
    } catch (e) {
      setLoadError(definitionErrorText(e, "The sources could not be loaded."));
    }
  }, [client]);

  useEffect(() => {
    void load();
  }, [load]);

  function replace(saved: DefinitionSourceResponse) {
    setSources((list) => {
      const rest = (list ?? []).filter((s) => s.id !== saved.id);
      return [...rest, saved].sort((a, b) =>
        a.display_name.toLowerCase().localeCompare(b.display_name.toLowerCase())
      );
    });
  }

  async function run(id: string, action: () => Promise<DefinitionSourceResponse | undefined>) {
    setBusy(id);
    setRowError(null);
    try {
      const updated = await action();
      if (updated) replace(updated);
    } catch (e) {
      setRowError(definitionErrorText(e, "That did not work."));
    } finally {
      setBusy(null);
    }
  }

  async function remove(id: string) {
    setBusy(id);
    setRowError(null);
    try {
      await client.admin.deleteDefinitionSource(id);
      setSources((list) => (list ?? []).filter((s) => s.id !== id));
      setConfirmingDelete(null);
    } catch (e) {
      setRowError(definitionErrorText(e, "The source could not be deleted."));
    } finally {
      setBusy(null);
    }
  }

  if (sources === null && !loadError) {
    return (
      <div className="flex items-center justify-center p-8" role="status">
        <Loader2 size={20} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4" data-testid="definition-sources-tab">
      <div className="flex items-center gap-3">
        <p className="max-w-2xl text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          A definition source is a web address that serves a catalogue of importable workspaces and
          services. CollHive contacts it only when you ask: on Refresh, or when you open Start from
          a definition.
        </p>
        <span className="ml-auto">
          <Btn
            data-agent-id="btn-add-definition-source"
            icon={<Plus size={13} />}
            onClick={() => setEditing("new")}
          >
            Add source
          </Btn>
        </span>
      </div>

      {editing && (
        <DefinitionSourcePanel
          key={editing === "new" ? "new" : editing.id}
          source={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={replace}
        />
      )}

      {loadError && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      )}
      {rowError && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {rowError}
        </p>
      )}

      {sources && sources.length === 0 && (
        <div
          className="flex flex-col gap-2 p-6 text-[13px]"
          data-testid="definition-sources-empty"
          style={{
            border: "1px solid var(--color-border-dark)",
            color: "var(--color-text-secondary)",
          }}
        >
          <span className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
            No definition sources yet
          </span>
          <span>
            A source lets you start a workspace or service from a ready-made definition, and tells
            you when a newer version exists. Add your company's own mirror, or any address that
            serves an index.json. The public CollHive definitions source will be offered here later.
          </span>
        </div>
      )}

      <ul className="flex flex-col">
        {(sources ?? []).map((source) => (
          <li
            key={source.id}
            data-testid={`definition-source-${source.id}`}
            className="flex flex-col gap-2 py-3"
            style={{ borderBottom: "1px solid var(--color-border-dark)" }}
          >
            <div className="flex flex-wrap items-center gap-2">
              <span
                className="text-sm font-semibold"
                style={{ color: "var(--color-text-primary)" }}
              >
                {source.display_name}
              </span>
              <Pill variant={source.enabled ? "success" : "muted"}>
                {source.enabled ? "Enabled" : "Disabled"}
              </Pill>
              {source.has_token && <Pill variant="muted">Token set</Pill>}
            </div>
            <span className="font-mono text-xs" style={{ color: "var(--color-text-secondary)" }}>
              {source.base_url}
            </span>
            <span
              className="text-xs"
              role={source.fetch_error ? "alert" : undefined}
              style={{
                color: source.fetch_error ? "var(--color-error)" : "var(--color-text-muted)",
              }}
            >
              {sourceFetchSummary(source)}
              {source.fetched_at && !source.fetch_error
                ? `, fetched ${relativeTime(source.fetched_at)}`
                : ""}
            </span>
            {confirmingDelete === source.id ? (
              <div className="flex items-center gap-2 text-[13px]">
                <span style={{ color: "var(--color-text-primary)" }}>
                  Delete {source.display_name}? Records imported from it keep their history.
                </span>
                <Btn
                  variant="destructive"
                  size="sm"
                  disabled={busy === source.id}
                  onClick={() => void remove(source.id)}
                >
                  Delete
                </Btn>
                <Btn variant="ghost" size="sm" onClick={() => setConfirmingDelete(null)}>
                  Cancel
                </Btn>
              </div>
            ) : (
              <div className="flex flex-wrap gap-2">
                <Btn
                  variant="ghost"
                  size="sm"
                  disabled={busy === source.id}
                  onClick={() =>
                    void run(source.id, () => client.admin.refreshDefinitionSource(source.id))
                  }
                >
                  {busy === source.id ? "Working..." : "Refresh"}
                </Btn>
                <Btn variant="ghost" size="sm" onClick={() => setEditing(source)}>
                  Edit
                </Btn>
                <Btn
                  variant="ghost"
                  size="sm"
                  data-agent-id={`btn-source-definitions-${source.id}`}
                  aria-expanded={viewing === source.id}
                  onClick={() => setViewing(viewing === source.id ? null : source.id)}
                >
                  Definitions
                </Btn>
                <Btn
                  variant="ghost"
                  size="sm"
                  disabled={busy === source.id}
                  onClick={() =>
                    void run(source.id, () =>
                      client.admin.updateDefinitionSource(source.id, { enabled: !source.enabled })
                    )
                  }
                >
                  {source.enabled ? "Disable" : "Enable"}
                </Btn>
                <Btn variant="ghost" size="sm" onClick={() => setConfirmingDelete(source.id)}>
                  Delete
                </Btn>
              </div>
            )}
            {viewing === source.id && (
              <SourceDefinitionsPanel
                source={source}
                busy={busy === source.id}
                onClose={() => setViewing(null)}
                onRefresh={() =>
                  void run(source.id, () => client.admin.refreshDefinitionSource(source.id))
                }
              />
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
