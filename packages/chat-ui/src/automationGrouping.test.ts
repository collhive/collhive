import type { AutomationOut } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { groupAutomationsByPersona } from "./automationGrouping";

function a(id: string, personaId: string | null, personaName: string | null): AutomationOut {
  return {
    id,
    display_name: id,
    persona_id: personaId,
    persona_name: personaName,
  } as AutomationOut;
}

describe("groupAutomationsByPersona", () => {
  const personas = [
    { id: "p2", name: "Zeta" },
    { id: "p1", name: "Alpha" },
  ];

  it("orders groups by the persona list (picker order), not alphabetically", () => {
    const groups = groupAutomationsByPersona(
      [a("x", "p1", "Alpha"), a("y", "p2", "Zeta")],
      personas
    );
    expect(groups.map((g) => g.heading)).toEqual(["Zeta", "Alpha"]);
  });

  it("puts a persona missing from the list (unreachable) after the reachable ones, by name", () => {
    const groups = groupAutomationsByPersona(
      [a("d1", "gone-b", "Beta"), a("x", "p1", "Alpha"), a("d2", "gone-a", "Aardvark")],
      personas
    );
    expect(groups.map((g) => g.heading)).toEqual(["Alpha", "Aardvark", "Beta"]);
  });

  it("keeps several automations of one persona together, in input order, and 'Other' last", () => {
    const groups = groupAutomationsByPersona(
      [a("n", null, null), a("1", "p2", "Zeta"), a("2", "p2", "Zeta")],
      personas
    );
    expect(groups.map((g) => [g.heading, g.automations.map((x) => x.id)])).toEqual([
      ["Zeta", ["1", "2"]],
      ["Other", ["n"]],
    ]);
  });
});
