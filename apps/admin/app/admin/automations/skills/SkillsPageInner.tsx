"use client";

import type { BackendSchemasSkillsSkillResponse } from "@collhive/types";
import { Layers, Loader2, Plus, Search, Trash2, X, Zap } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { HideableListPanel } from "@/app/admin/_components/HideableListPanel";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { BulkAddTools, skillToolKey } from "./_components/BulkAddTools";
import { DeleteSkillModal } from "./_components/DeleteSkillModal";
import { SkillBreadcrumb } from "./_components/SkillBreadcrumb";
import { SkillForm } from "./_components/SkillForm";
import { SkillListRow } from "./_components/SkillListRow";

type PanelMode =
  | { kind: "empty" }
  | { kind: "edit"; skill: BackendSchemasSkillsSkillResponse }
  | { kind: "new" }
  | { kind: "bulk" };

/**
 * The admin skill library (skill groups are
 * gone). A flat, filterable list: each row names the personas offering the
 * skill; attaching a skill to a persona happens on the Personas page.
 */
export function SkillsPageInner() {
  const client = useClient();
  const searchParams = useSearchParams();
  const deepLinkSkillId = searchParams.get("skill");
  const [skills, setSkills] = useState<BackendSchemasSkillsSkillResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [panel, setPanel] = useState<PanelMode>({ kind: "empty" });
  const [filterText, setFilterText] = useState("");
  const [deletingSkill, setDeletingSkill] = useState<BackendSchemasSkillsSkillResponse | null>(
    null
  );

  const selectedSkillId = panel.kind === "edit" ? panel.skill.id : null;

  const load = useCallback(async () => {
    const s = await client.admin.listSkills();
    setSkills(s);
    // Deep-link: pre-select skill from ?skill= param on first load only.
    if (deepLinkSkillId) {
      const found = s.find((sk) => sk.id === deepLinkSkillId);
      if (found) {
        setPanel((prev) => (prev.kind === "empty" ? { kind: "edit", skill: found } : prev));
      }
    }
  }, [client, deepLinkSkillId]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  // The assistant's create-skill flow navigates here on success; when we are
  // ALREADY on this route that navigation is a no-op, so reload on the
  // broadcast instead (see hooks/useAgentNavigateReload.ts).
  useAgentNavigateReload(load);

  // "Filter by skill/tool": a match on any declared tool's
  // mcp_tool name counts too, not just the skill's own name/display_name.
  const q = filterText.trim().toLowerCase();
  const filteredSkills = skills.filter(
    (s) =>
      !q ||
      s.name.toLowerCase().includes(q) ||
      (s.display_name ?? "").toLowerCase().includes(q) ||
      s.tools.some((t) => t.mcp_tool.toLowerCase().includes(q))
  );

  function handleSkillDeleted(id: string) {
    setSkills((prev) => prev.filter((s) => s.id !== id));
    setPanel((prev) => {
      if (prev.kind === "edit" && prev.skill.id === id) return { kind: "empty" };
      return prev;
    });
    setDeletingSkill(null);
  }

  function handleSkillSaved(saved: BackendSchemasSkillsSkillResponse) {
    setSkills((prev) => {
      const exists = prev.some((s) => s.id === saved.id);
      return exists ? prev.map((s) => (s.id === saved.id ? saved : s)) : [...prev, saved];
    });
    setPanel({ kind: "edit", skill: saved });
  }

  function handleBulkCreated(created: BackendSchemasSkillsSkillResponse[]) {
    setSkills((prev) => {
      const existingIds = new Set(prev.map((s) => s.id));
      const newOnes = created.filter((s) => !existingIds.has(s.id));
      return [...prev, ...newOnes];
    });
    setPanel({ kind: "empty" });
  }

  return (
    <div className="flex flex-1 overflow-hidden">
      {/* ── Left aside: the skill library ── */}
      <HideableListPanel
        storageKey="skills_list_collapsed"
        title="Skills"
        headerActions={
          <div className="flex items-center gap-1">
            <button
              type="button"
              data-agent-id="btn-bulk-add-skills"
              onClick={() => setPanel({ kind: "bulk" })}
              className="flex items-center gap-1 rounded-none px-2 py-1.5 text-xs transition-colors"
              style={{ color: "var(--color-text-muted)" }}
              title="Bulk add tools as skills"
            >
              <Layers size={12} /> Bulk add
            </button>
            <button
              type="button"
              id="btn-create-skill"
              data-agent-id="btn-create-skill"
              onClick={() => setPanel({ kind: "new" })}
              className="flex items-center gap-1 rounded-none px-2.5 py-1.5 text-xs transition-colors"
              style={{
                background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
                color: "var(--color-accent-text)",
              }}
            >
              <Plus size={12} /> New skill
            </button>
          </div>
        }
      >
        {skills.length > 0 && (
          <div className="relative px-2 py-1.5">
            <Search
              size={12}
              className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2"
              style={{ color: "var(--color-text-muted)" }}
            />
            <input
              type="text"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              onKeyDown={(e) => e.key === "Escape" && setFilterText("")}
              placeholder="Filter by skill or tool…"
              className="w-full rounded-none py-1 pl-5 pr-6 text-xs text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] outline-none"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                border: "1px solid var(--color-border-dark)",
              }}
            />
            {filterText !== "" && (
              <button
                type="button"
                onClick={() => setFilterText("")}
                className="absolute right-4 top-1/2 -translate-y-1/2 rounded-none p-0.5 transition-opacity hover:opacity-80"
                style={{ color: "var(--color-text-muted)" }}
                aria-label="Clear filter"
              >
                <X size={11} />
              </button>
            )}
          </div>
        )}
        {loading ? (
          <div className="flex h-24 items-center justify-center">
            <Loader2
              size={20}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
            />
          </div>
        ) : skills.length === 0 ? (
          <p className="p-4 text-sm" style={{ color: "var(--color-text-muted)" }}>
            No skills yet.
          </p>
        ) : filteredSkills.length === 0 ? (
          <p className="px-4 py-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
            No matching skills.
          </p>
        ) : (
          <div className="py-1">
            {filteredSkills.map((s) => (
              <SkillListRow
                key={s.id}
                skill={s}
                selected={selectedSkillId === s.id}
                onSelect={() => setPanel({ kind: "edit", skill: s })}
              />
            ))}
          </div>
        )}
      </HideableListPanel>

      {/* ── Right panel ── */}
      <div className="flex min-w-0 flex-1 flex-col overflow-y-auto p-4 sm:p-8">
        {panel.kind === "empty" && (
          <div
            className="flex flex-1 flex-col items-center justify-center gap-4"
            style={{ color: "var(--color-text-muted)" }}
          >
            <Zap size={40} />
            <p className="text-sm">Select a skill to edit, or add a new one.</p>
            <button
              type="button"
              onClick={() => setPanel({ kind: "new" })}
              className="flex items-center gap-2 rounded-none px-4 py-2 text-sm font-semibold"
              style={{ background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }}
            >
              <Plus size={14} /> New skill
            </button>
          </div>
        )}

        {panel.kind === "new" && (
          <div className="w-full max-w-md">
            <div className="mb-6">
              <SkillBreadcrumb current="New skill" />
              <h1
                className="text-2xl font-bold text-[var(--color-text-primary)]"
                style={{ letterSpacing: "-0.02em" }}
              >
                New Skill
              </h1>
            </div>
            <SkillForm onSaved={handleSkillSaved} onCancel={() => setPanel({ kind: "empty" })} />
          </div>
        )}

        {panel.kind === "bulk" && (
          <div className="w-full max-w-lg">
            <BulkAddTools
              existingSkillKeys={
                new Set(
                  skills.flatMap((s) =>
                    s.tools.map((t) => skillToolKey(t.mcp_server_id, t.mcp_tool))
                  )
                )
              }
              onCreated={handleBulkCreated}
              onCancel={() => setPanel({ kind: "empty" })}
            />
          </div>
        )}

        {panel.kind === "edit" && (
          <div className="w-full max-w-md">
            <div className="mb-6">
              <SkillBreadcrumb current={panel.skill.display_name} />
              <div className="flex items-center justify-between">
                <div>
                  <h1
                    className="text-2xl font-bold text-[var(--color-text-primary)]"
                    style={{ letterSpacing: "-0.02em" }}
                  >
                    {panel.skill.display_name}
                  </h1>
                  {/* Personal skills never reach the admin surface, so every
                      skill here is a library skill. */}
                  <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                    Skill · shared library
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setDeletingSkill(panel.skill)}
                  className="flex items-center gap-1.5 rounded-none border px-3 py-1.5 text-xs font-semibold uppercase tracking-wider transition-opacity hover:opacity-80"
                  style={{
                    border: "1px solid color-mix(in srgb, var(--color-error) 40%, transparent)",
                    color: "var(--color-error)",
                  }}
                >
                  <Trash2 size={13} /> Delete
                </button>
              </div>
            </div>
            <SkillForm
              key={panel.skill.id}
              skill={panel.skill}
              onSaved={handleSkillSaved}
              onCancel={() => setPanel({ kind: "empty" })}
            />
          </div>
        )}
      </div>

      {deletingSkill && (
        <DeleteSkillModal
          skill={deletingSkill}
          onClose={() => setDeletingSkill(null)}
          onDeleted={() => handleSkillDeleted(deletingSkill.id)}
        />
      )}
    </div>
  );
}
