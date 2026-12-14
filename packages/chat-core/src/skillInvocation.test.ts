import type { EmployeePersona } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { extraToolsLabel, filterInvocable, invocableSkills, slashQuery } from "./skillInvocation";
import type { EmployeeSkill } from "./useSkills";

function persona(id: string, attached: [string, string][] = []): EmployeePersona {
  const byServer = new Map<string, string[]>();
  for (const [server, tool] of attached) {
    byServer.set(server, [...(byServer.get(server) ?? []), tool]);
  }
  return {
    id,
    name: `Persona ${id}`,
    description: null,
    icon_url: null,
    skill_count: 0,
    servers: [...byServer].map(([sid, tools]) => ({
      mcp_server_id: sid,
      display_name: sid,
      tools: tools.map((name) => ({ name, description: null, restricted: false })),
    })),
  };
}

function skill(id: string, personaIds: string[], tools: [string, string][] = []): EmployeeSkill {
  return {
    id,
    name: id,
    display_name: `Skill ${id}`,
    description: null,
    persona_ids: personaIds,
    tools: tools.map(([mcp_server_id, mcp_tool]) => ({
      mcp_server_id,
      mcp_tool,
      classification: "read_only" as const,
    })),
  } as EmployeeSkill;
}

describe("invocableSkills", () => {
  it("lists the selected personas' skills in selection order, each once, under the first offering persona", () => {
    const a = persona("a");
    const b = persona("b");
    const c = persona("c");
    const skills = [skill("s1", ["a", "b"]), skill("s2", ["b"]), skill("s3", ["c"])];

    const rows = invocableSkills(skills, [a, b, c], ["b", "a"]);

    expect(rows.map((r) => [r.skill.id, r.persona.id])).toEqual([
      ["s1", "b"],
      ["s2", "b"],
    ]);
  });

  it("counts the tools a skill declares that the persona does not attach", () => {
    const p = persona("p", [["srv", "read"]]);
    const rows = invocableSkills(
      [
        skill(
          "s",
          ["p"],
          [
            ["srv", "read"],
            ["srv", "write"],
            ["other", "x"],
          ]
        ),
      ],
      [p],
      ["p"]
    );
    expect(rows[0].extraToolCount).toBe(2);
    expect(extraToolsLabel(2)).toBe("brings 2 extra tools");
    expect(extraToolsLabel(1)).toBe("brings 1 extra tool");
    expect(extraToolsLabel(0)).toBeNull();
  });

  it("skips a selected persona the caller does not reach", () => {
    expect(invocableSkills([skill("s", ["gone"])], [], ["gone"])).toEqual([]);
  });
});

describe("slashQuery / filterInvocable", () => {
  it("opens on a leading slash with no whitespace", () => {
    expect(slashQuery("/")).toBe("");
    expect(slashQuery("/inv")).toBe("inv");
    expect(slashQuery("/inv check")).toBeNull();
    expect(slashQuery("hello /inv")).toBeNull();
    expect(slashQuery("")).toBeNull();
  });

  it("filters by display name or name, case-insensitively", () => {
    const p = persona("p");
    const rows = invocableSkills([skill("invoice", ["p"]), skill("brief", ["p"])], [p], ["p"]);
    expect(filterInvocable(rows, "INV").map((r) => r.skill.id)).toEqual(["invoice"]);
    expect(filterInvocable(rows, "").map((r) => r.skill.id)).toEqual(["invoice", "brief"]);
  });
});
