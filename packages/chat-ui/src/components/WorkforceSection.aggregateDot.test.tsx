/**
 * The persona row's dot: the aggregate of the persona's loaded
 * conversation dots, replacing the always-green "Reachable" square. Most
 * urgent state wins (busy > needs_input > failed > ready > stopped), the label
 * carries the count, a quiet persona has none, the row keeps its own
 * accessible name, and the dot follows the rows live.
 */
import type { ConversationActivity, EmployeePersona } from "@collhive/types";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { makeConversation, makeGroup, makeView } from "../testing/conversationGroups";
import WithWorkforceOpen from "../testing/WithWorkforceOpen";
import WorkforceSection from "./WorkforceSection";

const PERSONA: EmployeePersona = {
  id: "p1",
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [],
};
const OTHER: EmployeePersona = { ...PERSONA, id: "p2", name: "Finance" };

function view(byPersona: Record<string, (ConversationActivity | null)[]>) {
  return makeView({
    groups: Object.entries(byPersona).map(([id, activities]) =>
      makeGroup({
        key: `p:${id}`,
        kind: "persona",
        name: id,
        persona_ids: [id],
        conversations: activities.map((activity, i) =>
          makeConversation({ id: `${id}-${i}`, activity })
        ),
      })
    ),
  });
}

function tree(conversationView: ReturnType<typeof makeView>) {
  return (
    <WithWorkforceOpen>
      {(open) => (
        <WorkforceSection
          personas={[PERSONA, OTHER]}
          skills={[]}
          skillsLoading={false}
          defaultExpandedPersonaId={null}
          onLoadSkill={vi.fn()}
          onTeachSkill={vi.fn()}
          onNewAutomation={vi.fn()}
          onOpenAutomation={vi.fn()}
          client={null}
          conversationView={conversationView}
          historyRefreshToken={0}
          onOpenHistoryConversation={vi.fn()}
          onOpenHistoryRunInstance={vi.fn()}
          showTools={false}
          workforceOpen={open}
        />
      )}
    </WithWorkforceOpen>
  );
}

const rowButton = (name: string) => screen.getByRole("button", { name });

describe("the persona row's aggregate dot", () => {
  it.each([
    [
      ["stopped", "ready", "failed", "needs_input", "busy", "busy"],
      "busy",
      "Working — 2 conversations",
    ],
    [
      ["stopped", "ready", "failed", "needs_input"],
      "needs_input",
      "Needs your input — 1 conversation",
    ],
    [["stopped", "ready", "failed", "failed"], "failed", "Failed — 2 conversations"],
    [["stopped", "ready", null], "ready", "Results ready — 1 conversation"],
    [["stopped", null], "stopped", "Stopped — 1 conversation"],
  ] as const)("%j shows %s", (activities, state, label) => {
    render(tree(view({ p1: [...activities] })));
    const dot = within(rowButton("Expand persona Sales Ops")).getByRole("img", { name: label });
    expect(dot).toHaveAttribute("data-activity", state);
    expect(dot).toHaveAttribute("title", label);
  });

  it("shows no dot for a quiet persona or one with no conversations, and no 'Reachable' title", () => {
    render(tree(view({ p1: [null, null] })));
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByTitle("Reachable")).not.toBeInTheDocument();
  });

  it("counts each persona's own group only", () => {
    render(tree(view({ p1: ["busy"], p2: ["failed", "failed", "failed"] })));
    expect(
      within(rowButton("Expand persona Sales Ops")).getByRole("img", {
        name: "Working — 1 conversation",
      })
    ).toBeInTheDocument();
    expect(
      within(rowButton("Expand persona Finance")).getByRole("img", {
        name: "Failed — 3 conversations",
      })
    ).toBeInTheDocument();
  });

  it("leaves the row's accessible name alone and exposes the label as its description", () => {
    render(tree(view({ p1: ["busy", "busy"] })));
    // Exact name: the dot's label is not swallowed into it.
    const row = screen.getByRole("button", { name: "Expand persona Sales Ops" });
    expect(row).toHaveAccessibleName("Expand persona Sales Ops");
    expect(row).toHaveAccessibleDescription("Working — 2 conversations");
  });

  it("follows the rows live: a new activity, a seen marker and a deleted row change or drop it", () => {
    const { rerender } = render(tree(view({ p1: ["ready", "ready"] })));
    expect(
      screen.getByRole("img", { name: "Results ready — 2 conversations" })
    ).toBeInTheDocument();

    rerender(tree(view({ p1: ["ready", "busy"] })));
    expect(screen.getByRole("img", { name: "Working — 1 conversation" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Working — 1 conversation" })).toHaveAttribute(
      "data-activity",
      "busy"
    );

    rerender(tree(view({ p1: [null, "ready"] })));
    expect(screen.getByRole("img", { name: "Results ready — 1 conversation" })).toBeInTheDocument();

    rerender(tree(view({ p1: [null, null] })));
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("the expanded card keeps the dot in its header, so opening a persona does not hide its state", () => {
    const { rerender } = render(tree(view({ p1: ["needs_input"] })));
    fireEvent.click(screen.getByRole("button", { name: "Expand persona Sales Ops" }));
    const header = screen.getByRole("button", { name: "Collapse persona Sales Ops" });
    expect(
      within(header).getByRole("img", { name: "Needs your input — 1 conversation" })
    ).toBeInTheDocument();
    rerender(tree(view({ p1: ["busy", "failed"] })));
    expect(
      within(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).getByRole("img", {
        name: "Working — 1 conversation",
      })
    ).toBeInTheDocument();
  });
});
