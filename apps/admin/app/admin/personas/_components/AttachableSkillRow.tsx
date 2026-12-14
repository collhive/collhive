"use client";

import type { PersonaAttachableSkill } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { AttachableRowBody } from "./AttachableRowBody";
import { ClassificationBadge } from "./ClassificationBadge";
import { SelectCheckbox } from "./SelectCheckbox";

/**
 * One row of the "Attach skills" `InlinePanel` (moved here
 * from the now-removed `/admin/personas/[id]/attach-skills` route, same
 * shape): a checkbox for an unattached
 * skill, tool-tag chips (with a "+N" overflow), and the read-only/read-write
 * badge.
 *
 * **Deviation from the design** (documented in UX.md): an already-attached
 * row shows a working **Detach** button in place of the old static
 * "already attached" label/disabled checkbox — this panel is now the ONLY
 * surface for managing a persona's skill attachments (the old detail pane's
 * separate hover-to-detach row list was removed along with the master/
 * detail layout), so the capability needed a new home rather than being
 * dropped.
 */
export function AttachableSkillRow({
  skill,
  selected,
  detaching,
  onToggle,
  onDetach,
}: {
  skill: PersonaAttachableSkill;
  selected: boolean;
  detaching: boolean;
  onToggle: () => void;
  onDetach: () => void;
}) {
  const rowStyle: React.CSSProperties = {
    borderBottom: "1px solid var(--color-border-dark)",
    background:
      selected && !skill.attached
        ? "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)"
        : "transparent",
    opacity: skill.attached ? 0.7 : 1,
  };

  if (skill.attached) {
    return (
      <div
        data-agent-id={`attachable-skill-row-${skill.id}`}
        className="flex w-full items-center gap-3 px-4 py-3 text-left"
        style={rowStyle}
      >
        <SelectCheckbox checked />
        <AttachableRowBody skill={skill} />
        <Btn
          variant="ghost"
          size="sm"
          data-agent-id={`btn-detach-skill-${skill.id}`}
          onClick={onDetach}
          disabled={detaching}
        >
          {detaching ? <Loader2 size={12} className="animate-spin" /> : "Detach"}
        </Btn>
        <ClassificationBadge mutating={skill.mutating} />
      </div>
    );
  }

  return (
    <button
      type="button"
      data-agent-id={`attachable-skill-row-${skill.id}`}
      onClick={onToggle}
      className="flex w-full items-center gap-3 px-4 py-3 text-left"
      style={rowStyle}
    >
      <SelectCheckbox checked={selected} />
      <AttachableRowBody skill={skill} />
      <ClassificationBadge mutating={skill.mutating} />
    </button>
  );
}
