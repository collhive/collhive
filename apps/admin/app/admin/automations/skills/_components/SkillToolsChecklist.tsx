"use client";

import type { McpServerResponse, ToolOut, WrapperResponse } from "@collhive/types";
import { AlertTriangle, ExternalLink, Loader2, Plus, X } from "lucide-react";
import { useState } from "react";
import { KIND_LABEL } from "@/app/admin/tools/mcp-servers/_components/McpServerKindBadge";
import {
  classificationLabel,
  declaredKey,
  parseDeclaredKey,
  resolveClassification,
} from "./declaredTools";

export interface ToolsSection {
  serverId: string;
  serverName: string;
  serverKind: string;
  tools: ToolOut[];
  loading: boolean;
}

interface SkillToolsChecklistProps {
  sections: ToolsSection[];
  /** Currently-declared (server, tool) pairs — the checkbox state. */
  checkedKeys: Set<string>;
  /** Each pair's own stored `mutating` override, if it's ever been
   * declared this session — see `SkillForm.tsx`'s `originalOverrides` doc.
   * Absent from this map means "genuinely new, no override". */
  originalOverrides: Map<string, boolean | null>;
  /** Resolves the "View in API Wrapper ↗" per-row link for `wrapper`-kind
   * sections (restores the old single-tool form's
   * deep link). */
  wrappers: WrapperResponse[];
  onToggle: (serverId: string, toolName: string) => void;
  /** Declares a tool by typed name — restores the old form's
   * `allowCustom` combobox capability. */
  onAddCustomTool: (serverId: string, toolName: string) => void;
  onRemoveSection: (serverId: string) => void;
  addableServers: McpServerResponse[];
  onAddServer: (serverId: string) => void;
}

/**
 * The declared-tools checklist — one
 * section per MCP server, each tool a checkbox with its resolved
 * classification. This replaces what used to be a single
 * server+tool picker ("the declared tool set becomes
 * editable... this is the point of the slice").
 *
 * Checked = declared on the skill; unchecked-but-listed = available on that
 * server but not (yet) declared — shown dimmed (e.g. an "events.delete" row), so an admin can see what else a server offers and
 * its classification before adding it.
 *
 * A DECLARED tool absent from the server's currently-fetched manifest (a
 * stale/renamed/removed operation) is rendered too, as a distinct
 * "not found in current manifest" row — previously
 * such a tool was invisible and individually unremovable (its declaration
 * survived a save, but nothing on screen showed it or let an admin drop
 * it). A manually-typed tool name (via the per-section "declare a tool by
 * name" input, restoring the old form's `allowCustom` capability) renders
 * through the exact same path, for the same reason: it also isn't in the
 * fetched manifest.
 */
export function SkillToolsChecklist({
  sections,
  checkedKeys,
  originalOverrides,
  wrappers,
  onToggle,
  onAddCustomTool,
  onRemoveSection,
  addableServers,
  onAddServer,
}: SkillToolsChecklistProps) {
  const [manualInputs, setManualInputs] = useState<Record<string, string>>({});

  function submitManual(serverId: string) {
    const raw = (manualInputs[serverId] ?? "").trim();
    if (!raw) return;
    onAddCustomTool(serverId, raw);
    setManualInputs((prev) => ({ ...prev, [serverId]: "" }));
  }

  function wrapperHrefFor(section: ToolsSection): string | null {
    if (section.serverKind !== "wrapper") return null;
    const wrapper = wrappers.find((w) => w.mcp_server_id === section.serverId);
    if (!wrapper) return null;
    // The standalone /admin/tools/api-wrappers/{id}/edit editor was retired for
    // an in-place edit view on the MCP Servers page (see
    // McpServersPageInner.test.tsx's explicit regression assertion that
    // the old href is never rendered there) — this restored link must point at the route that actually
    // exists. `?server=` deep-links to this server's row (the DataTable/RowMenu rewrite scrolls it into view and, for a
    // wrapper-kind row specifically, auto-opens its "Edit wrapper"
    // InlinePanel — the operations list's new home); there is no further
    // `?op=` deep link to one specific operation within it.
    return `/admin/tools/mcp-servers?server=${section.serverId}`;
  }

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-baseline gap-2.5">
        <span
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Tools this skill may use
        </span>
        <span className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
          declared, not inferred
        </span>
      </div>

      {sections.length === 0 ? (
        <p
          className="rounded-none border px-4 py-3 text-xs"
          style={{ borderColor: "var(--color-border-dark)", color: "var(--color-text-muted)" }}
        >
          No tools declared yet — add a server below to pick some.
        </p>
      ) : (
        <div
          className="overflow-hidden rounded-none border"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          {sections.map((section) => {
            const manifestNames = new Set(section.tools.map((t) => t.name));
            const phantomNames = Array.from(checkedKeys)
              .filter((k) => parseDeclaredKey(k).mcpServerId === section.serverId)
              .map((k) => parseDeclaredKey(k).mcpTool)
              .filter((name) => !manifestNames.has(name));

            return (
              <div key={section.serverId}>
                <div
                  className="flex items-center justify-between gap-2 px-4 py-2"
                  style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                >
                  <span
                    className="font-mono text-[10px] tracking-wider"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    {section.serverName}
                  </span>
                  <button
                    type="button"
                    data-agent-id={`skill-tools-remove-server-${section.serverId}`}
                    onClick={() => onRemoveSection(section.serverId)}
                    className="rounded-none p-0.5 transition-opacity hover:opacity-80"
                    style={{ color: "var(--color-text-muted)" }}
                    title={`Remove all ${section.serverName} tools from this skill`}
                    aria-label={`Remove all ${section.serverName} tools from this skill`}
                  >
                    <X size={12} />
                  </button>
                </div>

                {section.loading ? (
                  <div className="flex items-center gap-2 px-4 py-3">
                    <Loader2 size={12} className="animate-spin" />
                  </div>
                ) : section.tools.length === 0 && phantomNames.length === 0 ? (
                  <p className="px-4 py-3 text-xs" style={{ color: "var(--color-text-muted)" }}>
                    No tools found — refresh this server&apos;s manifest in Tools &rarr; MCP
                    servers.
                  </p>
                ) : (
                  <>
                    {section.tools.map((tool) => {
                      const key = declaredKey(section.serverId, tool.name);
                      const checked = checkedKeys.has(key);
                      const resolved = resolveClassification(
                        originalOverrides.get(key) ?? null,
                        tool.mutating
                      );
                      const { label, color, background } = classificationLabel(resolved);
                      const inputId = `skill-tool-checkbox-${section.serverId}-${tool.name}`;
                      const wrapperHref = wrapperHrefFor(section);
                      return (
                        <label
                          key={tool.name}
                          htmlFor={inputId}
                          className="flex cursor-pointer items-center gap-3 px-4 py-2.5"
                          style={{
                            borderBottom: "1px solid var(--color-border-dark)",
                            opacity: checked ? 1 : 0.55,
                          }}
                        >
                          <input
                            id={inputId}
                            data-agent-id={inputId}
                            type="checkbox"
                            checked={checked}
                            onChange={() => onToggle(section.serverId, tool.name)}
                            className="h-4 w-4 shrink-0 accent-amber-400"
                          />
                          <span className="flex-1 truncate font-mono text-xs text-[var(--color-text-primary)]">
                            {tool.name}
                          </span>
                          {wrapperHref && (
                            <a
                              href={wrapperHref}
                              onClick={(e) => e.stopPropagation()}
                              className="shrink-0 transition-colors"
                              style={{ color: "var(--color-text-muted)" }}
                              title="View in API Wrapper"
                              aria-label={`View ${tool.name} in API Wrapper`}
                            >
                              <ExternalLink size={11} />
                            </a>
                          )}
                          <span
                            className="shrink-0 rounded-none px-2 py-0.5 font-mono text-[10px]"
                            style={{ color, background }}
                          >
                            {label}
                          </span>
                        </label>
                      );
                    })}

                    {phantomNames.map((toolName) => {
                      const key = declaredKey(section.serverId, toolName);
                      const resolved = resolveClassification(
                        originalOverrides.get(key) ?? null,
                        null
                      );
                      const { label, color, background } = classificationLabel(resolved);
                      const inputId = `skill-tool-checkbox-${section.serverId}-${toolName}`;
                      return (
                        <label
                          key={toolName}
                          htmlFor={inputId}
                          data-agent-id={`skill-tool-phantom-${section.serverId}-${toolName}`}
                          className="flex cursor-pointer items-center gap-3 px-4 py-2.5"
                          style={{
                            borderBottom: "1px solid var(--color-border-dark)",
                            background:
                              "color-mix(in srgb, var(--color-attention) 5%, transparent)",
                          }}
                        >
                          <input
                            id={inputId}
                            data-agent-id={inputId}
                            type="checkbox"
                            checked
                            onChange={() => onToggle(section.serverId, toolName)}
                            className="h-4 w-4 shrink-0 accent-amber-400"
                          />
                          <AlertTriangle
                            size={11}
                            className="shrink-0"
                            style={{ color: "var(--color-attention)" }}
                          />
                          <span className="flex-1 truncate font-mono text-xs text-[var(--color-text-primary)]">
                            {toolName}
                          </span>
                          <span
                            className="shrink-0 text-[10px]"
                            style={{ color: "var(--color-attention)" }}
                            title="Not found in this server's current manifest — declared anyway; uncheck to remove it."
                          >
                            not in manifest
                          </span>
                          <span
                            className="shrink-0 rounded-none px-2 py-0.5 font-mono text-[10px]"
                            style={{ color, background }}
                          >
                            {label}
                          </span>
                        </label>
                      );
                    })}
                  </>
                )}

                <div className="flex items-center gap-2 px-4 py-2">
                  <input
                    type="text"
                    value={manualInputs[section.serverId] ?? ""}
                    onChange={(e) =>
                      setManualInputs((prev) => ({ ...prev, [section.serverId]: e.target.value }))
                    }
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        submitManual(section.serverId);
                      }
                    }}
                    placeholder="Declare a tool by name…"
                    data-agent-id={`skill-tools-manual-add-input-${section.serverId}`}
                    className="min-w-0 flex-1 rounded-none px-2 py-1 font-mono text-xs text-[var(--color-text-primary)] outline-none"
                    style={{
                      background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                      border: "1px solid var(--color-border-dark)",
                    }}
                  />
                  <button
                    type="button"
                    data-agent-id={`skill-tools-manual-add-submit-${section.serverId}`}
                    onClick={() => submitManual(section.serverId)}
                    className="flex shrink-0 items-center gap-1 rounded-none px-2 py-1 text-[10px] uppercase tracking-wider transition-opacity hover:opacity-80"
                    style={{ color: "var(--color-accent-text)" }}
                  >
                    <Plus size={11} /> Add
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {addableServers.length > 0 && (
        <select
          data-agent-id="skill-tools-add-server"
          value=""
          onChange={(e) => {
            if (e.target.value) onAddServer(e.target.value);
          }}
          className="w-full rounded-none px-3.5 py-2 text-xs outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            color: "var(--color-text-secondary)",
          }}
        >
          <option value="">+ Add tools from another server…</option>
          {addableServers.map((s) => (
            <option key={s.id} value={s.id}>
              {s.display_name} — {KIND_LABEL[s.kind] ?? s.kind}
            </option>
          ))}
        </select>
      )}

      <p className="text-[11px] leading-relaxed" style={{ color: "var(--color-text-muted)" }}>
        Every call is still checked per tool at dispatch — role grants and the autonomy ceiling
        apply to each of these, not to the skill as a whole.
      </p>
    </div>
  );
}
