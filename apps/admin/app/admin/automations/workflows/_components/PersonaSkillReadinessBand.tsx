"use client";

import type { PersonaSkillReadiness } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";

/** The band's headline — shared with tests and e2e. */
export const READINESS_NEEDS_ATTENTION_LABEL = "Needs attention";

/**
 * A blueprint's persona health marker. Every AI
 * step runs as the persona through which the employee reaches the
 * blueprint, so every persona it is attached to must offer each step's
 * skill. Renders nothing when they all do (`readiness.ready`).
 *
 * Not ready: "Needs attention" and one line per persona that does not offer
 * a step's skill ("Finance does not offer Invoice Check (step 2, Check
 * invoices)") — an employee reaching the blueprint through that persona has
 * every run refused, naming the persona, until the admin adds the skill to
 * the persona (or detaches the blueprint from it).
 *
 * `compact` is the blueprint list's in-row form (no explanatory sentence).
 */
export function PersonaSkillReadinessBand({
  readiness,
  compact = false,
}: {
  readiness: PersonaSkillReadiness | null | undefined;
  compact?: boolean;
}) {
  if (!readiness || readiness.ready) return null;
  const issues = readiness.issues ?? [];
  return (
    <div data-testid="persona-skill-readiness" data-ready="false" className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <Pill variant="warn">{READINESS_NEEDS_ATTENTION_LABEL}</Pill>
      </div>
      {issues.length > 0 && (
        <ul className="space-y-0.5 text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {issues.map((issue) => (
            <li key={`${issue.persona_id}:${issue.step_id}`}>{issue.message}</li>
          ))}
        </ul>
      )}
      {!compact && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Each step runs as the persona the employee reaches this blueprint through, so runs through
          a persona named above are refused until you add the skill to that persona, or detach the
          blueprint from it.
        </p>
      )}
    </div>
  );
}
