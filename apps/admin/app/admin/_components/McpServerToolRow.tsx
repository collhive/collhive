"use client";

import type { ToolOut } from "@collhive/types";
import Link from "next/link";
import type { PillVariant } from "@/app/admin/_components/Pill";
import { Pill } from "@/app/admin/_components/Pill";
import { ToolAskControl } from "@/app/admin/_components/ToolAskControl";
import { ToolInputSchema } from "@/app/admin/_components/ToolInputSchema";

/**
 * The tool's own inferred classification as a pill. Same tones the skill
 * editor gives it (`declaredTools.ts`'s `classificationLabel`: read-only in
 * the success colour, mutating in attention) and `SkillMutatingBadge`'s
 * muted "unclassified" — here unclassified keeps its own label rather than
 * reading as mutating, since this lists what the server says, not what
 * dispatch will fail-safe to.
 */
function classificationPill(mutating: boolean | null | undefined): {
  label: string;
  variant: PillVariant;
} {
  if (mutating === false) return { label: "Read-only", variant: "success" };
  if (mutating === true) return { label: "Mutating", variant: "warn" };
  return { label: "Unclassified", variant: "muted" };
}

/** The skill editor's own entry point: the skill library deep link. */
function skillEditorHref(skillId: string): string {
  return `/admin/automations/skills?skill=${encodeURIComponent(skillId)}`;
}

/** The Personas page's deep link (scrolls to and focuses the row). */
function personaHref(personaId: string): string {
  return `/admin/personas?persona=${encodeURIComponent(personaId)}`;
}

/**
 * One tool in the "View tools" panel: its name, description,
 * classification pill, the shared skills declaring it ("Used by", each a
 * link to that skill's editor) and a disclosure — closed by default —
 * showing its input schema as formatted JSON. "Used by" also names the shared personas attaching the tool —
 * by the whole manifest or by name — under their own "Personas" label,
 * each a link to the persona's row.
 */
export function McpServerToolRow({ serverId, tool }: { serverId: string; tool: ToolOut }) {
  const { label, variant } = classificationPill(tool.mutating);
  const usedBy = tool.used_by ?? [];
  const attachedBy = tool.attached_by ?? [];

  return (
    <li
      data-agent-id={`mcp-tool-${serverId}-${tool.name}`}
      className="flex flex-col gap-1.5 px-4 py-3"
      style={{ borderBottom: "1px solid var(--color-border-dark)" }}
    >
      <div className="flex items-center justify-between gap-3">
        <span
          className="truncate font-mono text-xs font-semibold"
          style={{ color: "var(--color-text-primary)" }}
        >
          {tool.name}
        </span>
        <Pill variant={variant}>{label}</Pill>
      </div>
      {tool.description && (
        <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {tool.description}
        </p>
      )}
      <div className="flex flex-wrap items-baseline gap-x-1.5 text-xs">
        <span style={{ color: "var(--color-text-muted)" }}>Used by</span>
        {usedBy.length === 0 && attachedBy.length === 0 && (
          <span style={{ color: "var(--color-text-muted)" }}>—</span>
        )}
        {usedBy.length > 0 && attachedBy.length > 0 && (
          <span style={{ color: "var(--color-text-muted)" }}>skills</span>
        )}
        {usedBy.length > 0 &&
          usedBy.map((skill, i) => (
            <span key={skill.skill_id}>
              <Link
                href={skillEditorHref(skill.skill_id)}
                className="underline-offset-2 hover:underline"
                style={{ color: "var(--color-accent-text)" }}
              >
                {skill.display_name}
              </Link>
              {i < usedBy.length - 1 && <span style={{ color: "var(--color-text-muted)" }}>,</span>}
            </span>
          ))}
        {attachedBy.length > 0 && (
          <span
            data-testid={`tool-attached-by-${tool.name}`}
            className="flex flex-wrap items-baseline gap-x-1.5"
          >
            <span style={{ color: "var(--color-text-muted)" }}>
              {usedBy.length > 0 ? "· personas" : "personas"}
            </span>
            {attachedBy.map((persona, i) => (
              <span key={persona.persona_id}>
                <Link
                  href={personaHref(persona.persona_id)}
                  className="underline-offset-2 hover:underline"
                  style={{ color: "var(--color-accent-text)" }}
                >
                  {persona.name}
                </Link>
                {i < attachedBy.length - 1 && (
                  <span style={{ color: "var(--color-text-muted)" }}>,</span>
                )}
              </span>
            ))}
          </span>
        )}
      </div>
      <ToolAskControl serverId={serverId} tool={tool} />
      <ToolInputSchema idKey={`${serverId}-${tool.name}`} schema={tool.input_schema} />
    </li>
  );
}
