/**
 * Groups the Automations screen's list under persona headings. Heading order is the order the persona list comes in (the
 * picker order the Workforce sidebar uses); a persona the caller can no
 * longer reach is absent from that list, so its (dormant) automations sort
 * after the reachable ones, by name — each still under its own persona's
 * heading, labelled on the row. An automation with no persona (none today
 * for a caller's own list) falls under a plain "Other" heading, last.
 */
import type { AutomationOut, EmployeePersona } from "@collhive/types";

export interface AutomationPersonaGroup {
  key: string;
  heading: string;
  automations: AutomationOut[];
}

export function groupAutomationsByPersona(
  automations: AutomationOut[],
  personas: Pick<EmployeePersona, "id" | "name">[]
): AutomationPersonaGroup[] {
  const order = new Map(personas.map((p, i) => [p.id, i]));
  const groups = new Map<string, AutomationPersonaGroup>();
  for (const automation of automations) {
    const key = automation.persona_id ?? "none";
    let group = groups.get(key);
    if (!group) {
      group = {
        key,
        heading:
          automation.persona_name ??
          personas.find((p) => p.id === automation.persona_id)?.name ??
          "Other",
        automations: [],
      };
      groups.set(key, group);
    }
    group.automations.push(automation);
  }
  const rank = (g: AutomationPersonaGroup): number =>
    g.key === "none" ? Number.MAX_SAFE_INTEGER : (order.get(g.key) ?? personas.length);
  return [...groups.values()].sort(
    (a, b) => rank(a) - rank(b) || a.heading.localeCompare(b.heading)
  );
}
