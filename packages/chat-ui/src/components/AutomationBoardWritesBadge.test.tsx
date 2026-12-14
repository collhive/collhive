import type { BlockedWriteTool } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";

const tool = (over: Partial<BlockedWriteTool>): BlockedWriteTool => ({
  server: "Mail",
  tool: "send",
  via: "persona",
  persona_name: "Finance",
  mcp_server_id: "srv-1",
  approval: "per_enabler",
  ...over,
});

describe("the admin's Writes badge", () => {
  it("groups the write tools per persona and says each enabler approves them", () => {
    render(
      <AutomationBoardBlockedMarker
        tools={[
          tool({}),
          tool({ tool: "draft" }),
          tool({ persona_name: "Support" }),
          tool({ via: "skill", persona_name: null, tool: "archive" }),
        ]}
      />
    );
    const badge = screen.getByTestId("automation-writes-badge");
    expect(badge.textContent).toContain("Writes");
    expect(badge.textContent).toContain("Each employee who enables it approves these");
    const groups = screen.getAllByTestId("automation-writes-badge-group").map((g) => g.textContent);
    expect(groups).toEqual([
      "Finance: Mail.send, Mail.draft",
      "Support: Mail.send",
      "The skill declares: Mail.archive",
    ]);
    // Never the red "blocked" wording an admin used to see.
    expect(screen.queryByTestId("automation-blocked-marker")).toBeNull();
  });

  it("an enabler's own view still shows needs-approval / approved, not the badge", () => {
    render(
      <AutomationBoardBlockedMarker
        tools={[
          tool({ approval: "needs_approval" }),
          tool({ tool: "draft", approval: "approved" }),
        ]}
      />
    );
    expect(screen.queryByTestId("automation-writes-badge")).toBeNull();
    expect(screen.getByTestId("automation-writes-needs-approval").textContent).toContain(
      "Mail.send"
    );
    expect(screen.getByTestId("automation-writes-approved").textContent).toContain("Mail.draft");
  });
});
