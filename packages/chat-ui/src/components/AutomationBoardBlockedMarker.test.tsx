/**
 * The writes marker of a step: on a step of an own automation each write
 * tool says whether its owner approved it for the step; without `approval` (an admin blueprint's
 * step, or writes switched off) it stays the "blocked - writes" marker.
 */
import type { BlockedWriteTool } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";

const tool = (over: Partial<BlockedWriteTool>): BlockedWriteTool => ({
  server: "Mail",
  tool: "send",
  via: "persona",
  persona_name: "Finance",
  ...over,
});

describe("AutomationBoardBlockedMarker", () => {
  it("lists a write tool that needs approval, and one that is approved, apart", () => {
    render(
      <AutomationBoardBlockedMarker
        tools={[
          tool({ approval: "needs_approval" }),
          tool({ tool: "draft", approval: "approved" }),
        ]}
      />
    );
    expect(screen.getByTestId("automation-writes-needs-approval").textContent).toBe(
      "Writes, needs approval: Mail.send"
    );
    expect(screen.getByTestId("automation-writes-approved").textContent).toBe(
      "Writes, approved: Mail.draft"
    );
    expect(screen.queryByTestId("automation-blocked-marker")).toBeNull();
  });

  it("shows only the state that exists", () => {
    render(<AutomationBoardBlockedMarker tools={[tool({ approval: "approved" })]} />);
    expect(screen.queryByTestId("automation-writes-needs-approval")).toBeNull();
    expect(screen.getByTestId("automation-writes-approved")).toBeTruthy();
  });

  it("stays the blocked marker for a tool with no approval state", () => {
    render(<AutomationBoardBlockedMarker tools={[tool({})]} />);
    expect(screen.getByTestId("automation-blocked-marker").textContent).toContain("blocked");
    expect(screen.queryByTestId("automation-writes-marker")).toBeNull();
  });
});
