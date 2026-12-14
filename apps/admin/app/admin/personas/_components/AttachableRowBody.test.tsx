/**
 * The "Attach skills" row's status line — a skill may use no
 * tools at all, and the line says "no tools" rather than "0 tools".
 */
import type { PersonaAttachableSkill } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AttachableRowBody } from "./AttachableRowBody";

function skill(overrides: Partial<PersonaAttachableSkill> = {}): PersonaAttachableSkill {
  return {
    id: "skill-1",
    display_name: "Prep account brief",
    tool_count: 2,
    server_names: ["inventory"],
    tool_names: ["get_account", "list_meetings"],
    mutating: false,
    attached: false,
    other_personas: [],
    ...overrides,
  };
}

describe("AttachableRowBody — status line", () => {
  it("counts a skill's tools and names its servers", () => {
    render(<AttachableRowBody skill={skill()} />);
    expect(screen.getByText("2 tools · inventory · no persona yet")).toBeTruthy();
  });

  it("says 'no tools' for a tool-less skill", () => {
    render(
      <AttachableRowBody
        skill={skill({ tool_count: 0, server_names: [], tool_names: [], attached: true })}
      />
    );
    expect(screen.getByText("no tools")).toBeTruthy();
    expect(screen.queryByText(/0 tools/)).toBeNull();
  });
});
