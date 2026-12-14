"use client";

import type {
  BackendSchemasSkillsSkillResponse,
  McpServerResponse,
  ToolOut,
} from "@collhive/types";
import { Layers, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { KIND_LABEL } from "@/app/admin/tools/mcp-servers/_components/McpServerKindBadge";
import { useClient } from "@/lib/client";

/**
 * Composite key for "skill already bound to this (server, tool)".
 *
 * "Already added" is matched on the tool identifier (mcp_tool) scoped to the
 * selected server — NOT the skill's name, which may differ from the tool
 * name. `|` is a safe separator because `mcp_server_id` is a UUID and cannot
 * contain it.
 */
export function skillToolKey(mcpServerId: string, mcpTool: string): string {
  return `${mcpServerId}|${mcpTool}`;
}

interface BulkAddToolsProps {
  /** Keys of the tools library skills already declare — see {@link skillToolKey}. */
  existingSkillKeys: Set<string>;
  onCreated: (created: BackendSchemasSkillsSkillResponse[]) => void;
  onCancel: () => void;
}

export function BulkAddTools({ existingSkillKeys, onCreated, onCancel }: BulkAddToolsProps) {
  const client = useClient();

  const [servers, setServers] = useState<McpServerResponse[]>([]);
  const [selectedServerId, setSelectedServerId] = useState<string>("");
  const [tools, setTools] = useState<ToolOut[]>([]);
  const [toolsLoading, setToolsLoading] = useState(false);
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [summary, setSummary] = useState<{ created: number; skipped: number } | null>(null);

  useEffect(() => {
    client.admin
      .listMcpServers()
      .then(setServers)
      .catch(() => {});
  }, [client]);

  useEffect(() => {
    if (!selectedServerId) {
      setTools([]);
      setChecked(new Set());
      return;
    }
    setToolsLoading(true);
    setChecked(new Set());
    setSummary(null);
    client.admin
      .listMcpServerTools(selectedServerId)
      .then(setTools)
      .catch(() => setTools([]))
      .finally(() => setToolsLoading(false));
  }, [selectedServerId, client]);

  // A tool is already added iff a library skill is bound to the SAME server
  // and the SAME tool identifier (mcp_tool). Match on the tool id, not the name.
  const isAlreadyAdded = (toolName: string) =>
    existingSkillKeys.has(skillToolKey(selectedServerId, toolName));

  // Tools that are not already added (selectable).
  const selectableTools = tools.filter((t) => !isAlreadyAdded(t.name));

  function toggleTool(name: string) {
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(name)) {
        next.delete(name);
      } else {
        next.add(name);
      }
      return next;
    });
  }

  function selectAll() {
    setChecked(new Set(selectableTools.map((t) => t.name)));
  }

  function clearAll() {
    setChecked(new Set());
  }

  async function submit() {
    if (!selectedServerId || checked.size === 0) return;
    setSubmitting(true);
    setError(null);
    setSummary(null);
    try {
      const result = await client.admin.bulkCreateSkills({
        mcp_server_id: selectedServerId,
        mcp_tools: Array.from(checked),
      });
      setSummary({ created: result.created.length, skipped: result.skipped.length });
      onCreated(result.created);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create skills");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="space-y-5">
      <div className="flex items-center gap-2">
        <Layers size={18} style={{ color: "var(--color-accent-text)" }} />
        <h1
          className="text-2xl font-bold text-[var(--color-text-primary)]"
          style={{ letterSpacing: "-0.02em" }}
        >
          Bulk add tools as skills
        </h1>
      </div>

      {/* MCP server select */}
      <div className="flex flex-col gap-1.5">
        <label
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
          htmlFor="bulk-mcp-server"
        >
          MCP Server
        </label>
        <select
          id="bulk-mcp-server"
          value={selectedServerId}
          onChange={(e) => setSelectedServerId(e.target.value)}
          className="w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
          }}
        >
          <option value="">— select a server —</option>
          {servers.map((srv) => (
            <option key={srv.id} value={srv.id}>
              {srv.display_name} — {KIND_LABEL[srv.kind] ?? srv.kind}
            </option>
          ))}
        </select>
      </div>

      {/* Tools checklist */}
      {selectedServerId && (
        <div className="flex flex-col gap-2">
          <div className="flex items-center justify-between">
            <span
              className="text-xs font-semibold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
            >
              Tools
              {toolsLoading && (
                <Loader2
                  size={10}
                  className="ml-1.5 inline animate-spin"
                  style={{ color: "var(--color-text-muted)" }}
                />
              )}
            </span>
            {!toolsLoading && selectableTools.length > 0 && (
              <div className="flex items-center gap-2">
                <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  {checked.size} selected
                </span>
                <button
                  type="button"
                  onClick={selectAll}
                  className="text-xs transition-opacity hover:opacity-70"
                  style={{ color: "var(--color-accent-text)" }}
                >
                  Select all
                </button>
                <button
                  type="button"
                  onClick={clearAll}
                  className="text-xs transition-opacity hover:opacity-70"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Clear
                </button>
              </div>
            )}
          </div>

          {toolsLoading ? null : tools.length === 0 ? (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              No tools found — refresh this server&apos;s manifest in Tools &rarr; MCP servers.
            </p>
          ) : (
            <div
              className="flex max-h-72 flex-col gap-1 overflow-y-auto rounded-none p-2"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                border: "1px solid var(--color-border-dark)",
              }}
            >
              {tools.map((tool) => {
                const alreadyAdded = isAlreadyAdded(tool.name);
                const isChecked = checked.has(tool.name);
                return (
                  <label
                    key={tool.name}
                    className="flex cursor-pointer items-start gap-2.5 rounded-none px-2 py-1.5 transition-colors"
                    style={{
                      opacity: alreadyAdded ? 0.5 : 1,
                      cursor: alreadyAdded ? "default" : "pointer",
                      background: isChecked
                        ? "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)"
                        : "transparent",
                    }}
                  >
                    <input
                      type="checkbox"
                      checked={isChecked}
                      disabled={alreadyAdded}
                      onChange={() => !alreadyAdded && toggleTool(tool.name)}
                      className="mt-0.5 h-4 w-4 shrink-0 accent-amber-400"
                    />
                    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-medium text-[var(--color-text-primary)]">
                          {tool.name}
                        </span>
                        {alreadyAdded && (
                          <span
                            className="shrink-0 rounded-none px-1.5 py-0.5 text-xs"
                            style={{
                              background:
                                "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
                              color: "var(--color-accent-text)",
                              fontSize: "0.6rem",
                            }}
                          >
                            already added
                          </span>
                        )}
                      </div>
                      {tool.description && (
                        <p
                          className="text-xs"
                          style={{ color: "var(--color-text-muted)", lineHeight: 1.4 }}
                        >
                          {tool.description}
                        </p>
                      )}
                    </div>
                  </label>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Role-grant note */}
      {selectedServerId && !toolsLoading && tools.length > 0 && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          New skills won&apos;t be available to users until granted per role — visit{" "}
          <span style={{ color: "var(--color-text-secondary)" }}>Admin &rsaquo; Roles</span> to
          enable them.
        </p>
      )}

      {/* Summary */}
      {summary && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {summary.created > 0 ? (
            <>
              Created <span className="text-[var(--color-text-primary)]">{summary.created}</span>{" "}
              skill
              {summary.created !== 1 ? "s" : ""}
              {summary.skipped > 0 ? `, skipped ${summary.skipped}` : ""}.
            </>
          ) : (
            <>
              All {summary.skipped} tool{summary.skipped !== 1 ? "s" : ""} were skipped (already
              exist or unknown).
            </>
          )}
        </p>
      )}

      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      {/* Actions */}
      <div className="flex justify-end gap-3 pt-2">
        <Btn variant="ghost" onClick={onCancel}>
          Cancel
        </Btn>
        <Btn onClick={submit} disabled={submitting || checked.size === 0}>
          {submitting ? <Loader2 size={14} className="animate-spin" /> : <Layers size={14} />} Add{" "}
          {checked.size > 0 ? `${checked.size} ` : ""}skill{checked.size !== 1 ? "s" : ""}
        </Btn>
      </div>
    </div>
  );
}
