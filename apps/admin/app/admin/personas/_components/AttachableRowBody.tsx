"use client";

import type { PersonaAttachableSkill } from "@collhive/types";

const MAX_VISIBLE_TAGS = 3;

/**
 * `other_personas` (in the `PersonaAttachableSkill` schema) is
 * every OTHER persona that also has this skill attached, computed by the
 * backend regardless of whether it's attached to the CURRENT persona too
 * (`backend/services/personas.py::list_attachable_skills`) — so this line
 * shows it in both states (this panel is now the only
 * place a shared skill's "also in" fact is visible, since the old detail
 * pane's own `PersonaSkillSummary.also_in` list was removed along with
 * that pane; using this field instead of dropping the fact keeps parity
 * with no second endpoint needed). "also in" when already attached to
 * THIS persona too (mirrors the old detail pane's own copy); "used by"
 * when not — matching the old attach-skills page's copy for that case.
 */
function statusLine(skill: PersonaAttachableSkill): string {
  // A skill may use no tools at all — "no tools", not "0 tools".
  const toolWord =
    skill.tool_count === 0
      ? "no tools"
      : `${skill.tool_count} tool${skill.tool_count === 1 ? "" : "s"}`;
  const servers = skill.server_names.join(" + ");
  const base = servers ? `${toolWord} · ${servers}` : toolWord;
  if (skill.other_personas.length === 0) {
    return skill.attached ? base : `${base} · no persona yet`;
  }
  const verb = skill.attached ? "also in" : "used by";
  return `${base} · ${verb} ${skill.other_personas.join(", ")}`;
}

/** Name/status-line/tool-tag-chips body shared by every row of the "Attach
 * skills" `InlinePanel` (`AttachableSkillRow.tsx`). */
export function AttachableRowBody({ skill }: { skill: PersonaAttachableSkill }) {
  const visibleTags = skill.tool_names.slice(0, MAX_VISIBLE_TAGS);
  const overflow = skill.tool_names.length - visibleTags.length;
  return (
    <div className="min-w-0 flex-1">
      <div className="truncate text-sm text-[var(--color-text-primary)]">{skill.display_name}</div>
      <div className="mt-0.5 truncate text-[11px]" style={{ color: "var(--color-text-muted)" }}>
        {statusLine(skill)}
      </div>
      {skill.tool_names.length > 0 && (
        <div className="mt-1.5 flex flex-wrap gap-1">
          {visibleTags.map((tool) => (
            <span
              key={tool}
              className="rounded-none font-mono text-[9px]"
              style={{
                color: "var(--color-text-secondary)",
                border: "1px solid var(--color-border-dark)",
                padding: "1px 6px",
              }}
            >
              {tool}
            </span>
          ))}
          {overflow > 0 && (
            <span
              className="rounded-none font-mono text-[9px]"
              style={{
                color: "var(--color-text-secondary)",
                border: "1px solid var(--color-border-dark)",
                padding: "1px 6px",
              }}
            >
              +{overflow}
            </span>
          )}
        </div>
      )}
    </div>
  );
}
