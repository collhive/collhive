/**
 * The Workforce sidebar persona subtitle text (first shipped
 * `"{N} skills"`; a `"· {M}
 * automations"` fragment is restored now that `persona_automations` has a reader —
 * e.g. `"6 skills · 2 automations"`, `"4 skills · 1 automation"`, `"8 skills · no automations"`).
 *
 * Shared by `WorkforcePersonaCard.tsx` (expanded) and
 * `WorkforcePersonaRow.tsx` (collapsed) — both render the identical text
 * for the identical persona, so the pluralization/zero-case rules live in
 * exactly one place.
 */
export function formatWorkforceSubtitle(skillCount: number, automationCount: number): string {
  const skillsPart = `${skillCount} ${skillCount === 1 ? "skill" : "skills"}`;
  const automationsPart =
    automationCount === 0
      ? "no automations"
      : `${automationCount} ${automationCount === 1 ? "automation" : "automations"}`;
  return `${skillsPart} · ${automationsPart}`;
}
