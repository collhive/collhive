"use client";

import type { BackendSchemasSkillsSkillResponse } from "@collhive/types";
import { Zap } from "lucide-react";
import { Pill } from "@/app/admin/_components/Pill";
import { effectiveMutating } from "./declaredTools";
import { SkillMutatingBadge } from "./SkillMutatingBadge";

interface SkillListRowProps {
  skill: BackendSchemasSkillsSkillResponse;
  selected: boolean;
  onSelect: () => void;
}

/**
 * One skill in the Skills page's flat library list (skill
 * groups are gone). Shows the skill's name, its effective classification,
 * and the personas offering it; a skill
 * no persona offers is reachable by nobody, which the muted "No persona"
 * marker says.
 */
export function SkillListRow({ skill: s, selected, onSelect }: SkillListRowProps) {
  const personaNames = (s.personas ?? []).map((p) => p.name);
  return (
    // Bare `data-agent-id={s.id}` is the admin-agent focus
    // target for skills_write.
    <div
      data-agent-id={s.id}
      data-testid={`skill-row-${s.id}`}
      tabIndex={-1}
      className="mx-1 flex w-[calc(100%-0.5rem)] rounded-none transition-colors"
      style={{
        background: selected
          ? "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)"
          : "transparent",
        border: selected ? "1px solid var(--color-border-accent)" : "1px solid transparent",
      }}
    >
      <button
        type="button"
        onClick={onSelect}
        className="flex min-w-0 flex-1 flex-col gap-1 px-3 py-2 text-left"
      >
        <span className="flex min-w-0 items-center gap-2">
          <Zap
            size={13}
            style={{
              color: selected ? "var(--color-accent-text)" : "var(--color-text-muted)",
              flexShrink: 0,
            }}
          />
          <span
            className="truncate text-sm"
            style={{
              color: selected ? "var(--color-accent-text)" : "var(--color-text-primary)",
            }}
          >
            {s.display_name}
          </span>
          {/* Effective classification across the whole declared tool set
              (fail-safe — see declaredTools.ts's effectiveMutating), from
              each tool's raw stored override only. A skill declaring no
              tools has no classification — it answers from
              its instructions — so it says "no tools" instead. */}
          {s.tools.length === 0 ? (
            <span
              className="shrink-0"
              data-testid={`skill-no-tools-${s.id}`}
              title="This skill uses no tools — it answers from its instructions."
            >
              <Pill variant="muted">no tools</Pill>
            </span>
          ) : (
            <SkillMutatingBadge mutating={effectiveMutating(s.tools)} />
          )}
        </span>
        <span
          className="truncate pl-5 text-xs"
          data-testid={`skill-personas-${s.id}`}
          style={{ color: "var(--color-text-muted)" }}
          title={
            personaNames.length === 0
              ? "No persona offers this skill — nobody can use it until a persona attaches it."
              : `Offered by ${personaNames.join(", ")}`
          }
        >
          {personaNames.length === 0 ? "No persona" : personaNames.join(" · ")}
        </span>
      </button>
    </div>
  );
}
