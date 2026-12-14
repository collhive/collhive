/**
 * Many-open Workforce cards, the plain, untinted + buttons
 * and the DEBUG-gated Tools section.
 */
import type { EmployeePersona } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { makeConversation, makeGroup, makeView } from "../testing/conversationGroups";
import WithWorkforceOpen from "../testing/WithWorkforceOpen";
import WorkforceSection from "./WorkforceSection";

const noop = () => {};
const persona = (id: string, name: string, withTools = false): EmployeePersona => ({
  id,
  name,
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [],
  servers: withTools
    ? [
        {
          mcp_server_id: `srv-${id}`,
          display_name: "CRM",
          tools: [{ name: "lookup", description: null, restricted: false }],
        },
      ]
    : [],
});
const A = persona("pa", "Alpha", true);
const B = persona("pb", "Bravo");
const C = persona("pc", "Charlie");

function section(
  props: {
    defaultExpandedPersonaId?: string | null;
    showTools?: boolean;
    view?: ReturnType<typeof makeView>;
  } = {}
) {
  return (
    <WithWorkforceOpen>
      {(open) => (
        <WorkforceSection
          workforceOpen={open}
          personas={[A, B, C]}
          skills={[]}
          skillsLoading={false}
          defaultExpandedPersonaId={props.defaultExpandedPersonaId ?? null}
          onLoadSkill={noop}
          onTeachSkill={noop}
          onNewAutomation={noop}
          onOpenAutomation={noop}
          client={null}
          conversationView={props.view ?? makeView()}
          historyRefreshToken={0}
          onOpenHistoryConversation={noop}
          onOpenHistoryRunInstance={noop}
          showTools={props.showTools ?? false}
        />
      )}
    </WithWorkforceOpen>
  );
}

const collapseBtn = (n: string) => screen.queryByRole("button", { name: `Collapse persona ${n}` });
const expandBtn = (n: string) => screen.queryByRole("button", { name: `Expand persona ${n}` });

describe("WorkforceSection — many open", () => {
  it("open A then B: both open; B's header closes B only; all closed is reachable and sticky", async () => {
    const user = userEvent.setup({ delay: null });
    const { rerender } = render(section());
    await user.click(expandBtn("Alpha") as HTMLElement);
    await user.click(expandBtn("Bravo") as HTMLElement);
    expect(collapseBtn("Alpha")).toHaveAttribute("aria-expanded", "true");
    expect(collapseBtn("Bravo")).toHaveAttribute("aria-expanded", "true");

    await user.click(collapseBtn("Bravo") as HTMLElement);
    expect(collapseBtn("Alpha")).toBeInTheDocument();
    expect(expandBtn("Bravo")).toHaveAttribute("aria-expanded", "false");

    await user.click(collapseBtn("Alpha") as HTMLElement);
    rerender(section());
    expect(screen.queryByRole("button", { name: /^Collapse persona/ })).not.toBeInTheDocument();
  });

  it("a target change adds the new target without closing others", () => {
    const { rerender } = render(section({ defaultExpandedPersonaId: "pa" }));
    expect(collapseBtn("Alpha")).toBeInTheDocument();
    rerender(section({ defaultExpandedPersonaId: "pb" }));
    expect(collapseBtn("Alpha")).toBeInTheDocument();
    expect(collapseBtn("Bravo")).toBeInTheDocument();
    rerender(section({ defaultExpandedPersonaId: null }));
    expect(collapseBtn("Alpha")).toBeInTheDocument();
    expect(collapseBtn("Bravo")).toBeInTheDocument();
  });

  it("a closed home card stays closed across re-renders while the target is unchanged", async () => {
    const user = userEvent.setup({ delay: null });
    const group = makeGroup({
      key: "p:pa",
      kind: "persona",
      name: "Alpha",
      persona_ids: ["pa"],
      conversations: [makeConversation({ id: "c1", title: "Home chat" })],
    });
    const view = makeView({ groups: [group], selectedId: "c1" });
    const { rerender } = render(section({ view }));
    expect(collapseBtn("Alpha")).toBeInTheDocument();
    await user.click(collapseBtn("Alpha") as HTMLElement);
    rerender(section({ view: makeView({ groups: [group], selectedId: "c1" }) }));
    expect(expandBtn("Alpha")).toBeInTheDocument();
  });

  it("collapsing moves keyboard focus to the row that replaces the card, and back", async () => {
    const user = userEvent.setup({ delay: null });
    render(section({ defaultExpandedPersonaId: "pa" }));
    (collapseBtn("Alpha") as HTMLElement).focus();
    await user.keyboard("{Enter}");
    expect(expandBtn("Alpha")).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(collapseBtn("Alpha")).toHaveFocus();
  });

  it("a non-persona group header toggles with aria-expanded", async () => {
    const user = userEvent.setup({ delay: null });
    const other = makeGroup({
      conversations: [makeConversation({ id: "o1", title: "Legacy chat" })],
    });
    render(section({ view: makeView({ groups: [other] }) }));
    const open = screen.getByRole("button", { name: "Expand group Other conversations" });
    expect(open).toHaveAttribute("aria-expanded", "false");
    await user.click(open);
    expect(screen.getByText("Legacy chat")).toBeInTheDocument();
    const close = screen.getByRole("button", { name: "Collapse group Other conversations" });
    expect(close).toHaveAttribute("aria-expanded", "true");
    await user.click(close);
    expect(screen.queryByText("Legacy chat")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Expand group Other conversations" })).toHaveFocus();
  });
});

describe("WorkforceSection — the + buttons are plain, untinted", () => {
  it("Teach + shares its look with New automation +: no tint, border or weight", () => {
    render(section({ defaultExpandedPersonaId: "pa" }));
    const teach = screen.getByRole("button", { name: /^Teach .+ a skill$/ });
    const auto = screen.getByRole("button", { name: /^New automation on / });
    for (const prop of [
      "background",
      "borderLeftWidth",
      "borderLeftStyle",
      "color",
      "fontWeight",
      "width",
      "height",
    ] as const) {
      expect(teach.style[prop]).toBe(auto.style[prop]);
    }
    expect(teach.style.fontWeight).toBe("");
  });
});

describe("WorkforceSection — Tools only with DEBUG", () => {
  it("renders no Tools section when showTools is false; flipping the prop adds/removes it live", () => {
    const { rerender } = render(section({ defaultExpandedPersonaId: "pa", showTools: false }));
    expect(screen.queryByText(/tools/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId("workforce-tools-list")).not.toBeInTheDocument();

    rerender(section({ defaultExpandedPersonaId: "pa", showTools: true }));
    expect(screen.getByTestId("workforce-tools-list")).toBeInTheDocument();

    rerender(section({ defaultExpandedPersonaId: "pa", showTools: false }));
    expect(screen.queryByTestId("workforce-tools-list")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /tools/i })).not.toBeInTheDocument();
  });
});
