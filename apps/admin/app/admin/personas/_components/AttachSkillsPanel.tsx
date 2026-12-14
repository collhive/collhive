"use client";

import type { PersonaAttachableSkill } from "@collhive/types";
import { Check, Loader2, Search } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { AttachableSkillRow } from "./AttachableSkillRow";

function matches(skill: PersonaAttachableSkill, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (skill.display_name.toLowerCase().includes(q)) return true;
  return skill.tool_names.some((t) => t.toLowerCase().includes(q));
}

/**
 * "Attach skills" `InlinePanel` content, under a persona's row on
 * `/admin/personas` — replaces the full-page
 * `/admin/personas/[id]/attach-skills` route (it uses the same inline-panel
 * pattern as the rest of the page). Search-by-skill-or-tool, multi-select, already-attached rows
 * show a Detach button (see `AttachableSkillRow`'s own doc for why).
 */
export function AttachSkillsPanel({
  personaId,
  onAttached,
  onChanged,
  onCancel,
}: {
  personaId: string;
  /** Called after a successful "Attach N skills" — closes the panel. */
  onAttached: () => void;
  /** Called after any change (attach or detach) that should refresh the
   * main table's row counts WITHOUT closing the panel — e.g. a detach. */
  onChanged: () => void;
  /** The footer's own "Cancel" — matches the design's footer alongside the
   * panel header's separate "Close" (both dismiss without side effects). */
  onCancel: () => void;
}) {
  const client = useClient();
  const [skills, setSkills] = useState<PersonaAttachableSkill[]>([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);
  const [detachingId, setDetachingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function reload() {
    const list = await client.admin.listAttachableSkills(personaId);
    setSkills(list);
  }

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    client.admin
      .listAttachableSkills(personaId)
      .then((list) => {
        if (!cancelled) setSkills(list);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : "Failed to load skills");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, personaId]);

  const filtered = useMemo(() => skills.filter((s) => matches(s, query)), [skills, query]);

  function toggle(skillId: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(skillId)) next.delete(skillId);
      else next.add(skillId);
      return next;
    });
  }

  async function attachSelected() {
    if (selected.size === 0) return;
    setSaving(true);
    setError(null);
    // Mirrors
    // AttachAutomationsPanel's own rule exactly (only reload/onChanged
    // when something ACTUALLY changed server-side) and removes each
    // succeeded id from `selected` as it lands, so a retry after a
    // partial failure re-POSTs only the ones that actually failed
    // (attach is idempotent server-side either way, but this is the
    // honest state to show, not just a harmless duplicate call).
    let attachedAny = false;
    try {
      for (const skillId of selected) {
        await client.admin.attachSkillToPersona(personaId, { skill_id: skillId });
        attachedAny = true;
        setSelected((prev) => {
          const next = new Set(prev);
          next.delete(skillId);
          return next;
        });
      }
      onAttached();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to attach skills");
      if (attachedAny) {
        await reload();
        onChanged();
      }
    } finally {
      setSaving(false);
    }
  }

  async function detach(skillId: string) {
    setDetachingId(skillId);
    setError(null);
    try {
      await client.admin.detachSkillFromPersona(personaId, skillId);
      await reload();
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to detach skill");
    } finally {
      setDetachingId(null);
    }
  }

  return (
    <div>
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
          data-agent-id="attach-skills-search"
          className="w-full bg-transparent text-[var(--color-text-primary)] outline-none placeholder:text-inherit"
          placeholder="Search by skill or tool…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          // biome-ignore lint/a11y/noAutofocus: this input is InlinePanel's own initial-focus target
          autoFocus
        />
      </div>

      <div
        className="max-h-72 overflow-y-auto"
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
        ) : filtered.length === 0 ? (
          <p className="p-4 text-sm" style={{ color: "var(--color-text-muted)" }}>
            No skills match.
          </p>
        ) : (
          filtered.map((skill) => (
            <AttachableSkillRow
              key={skill.id}
              skill={skill}
              selected={selected.has(skill.id)}
              detaching={detachingId === skill.id}
              onToggle={() => toggle(skill.id)}
              onDetach={() => detach(skill.id)}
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
          {selected.size} selected
        </span>
        <span className="flex-1" />
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn
          variant="primary"
          size="sm"
          onClick={attachSelected}
          disabled={saving || selected.size === 0}
        >
          {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Attach{" "}
          {selected.size} skill{selected.size === 1 ? "" : "s"}
        </Btn>
      </div>
    </div>
  );
}
