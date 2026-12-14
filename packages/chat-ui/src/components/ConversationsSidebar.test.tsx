/**
 * ConversationsSidebar's persona-partitioned conversation groups (decision
 *  * 2026-10-20): the flat Automations / Pinned / Conversations
 * list is gone; every conversation is listed once, in its persona's card, a
 * combined group ("Analyst & Planner") or "Other conversations", each
 * with pin + delete per row, a delete-all icon (confirm names the group and
 * the count), and "Show all" / "Show less". Presentational: props in, JSX
 * out, so this drives the real component tree.
 */

import { ApiError } from "@collhive/api-client";
import type { EmployeePersona } from "@collhive/types";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  makeConversation,
  makeGroup,
  makeGroupsProp,
  openPersonaHistory,
} from "../testing/conversationGroups";
import WithWorkforceOpen from "../testing/WithWorkforceOpen";
import ConversationsSidebar from "./ConversationsSidebar";

const noop = () => {};

const ANALYST: EmployeePersona = {
  id: "p-acc",
  name: "Analyst",
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [],
};
const PLANNER: EmployeePersona = { ...ANALYST, id: "p-org", name: "Planner" };

function sidebarElement(
  props: {
    groups?: ReturnType<typeof makeGroup>[];
    expanded?: string[];
    personas?: EmployeePersona[];
    defaultExpandedPersonaId?: string | null;
    selectedId?: string | null;
    onSelect?: (id: string) => void;
    onDelete?: (id: string) => void;
    onDeleteGroup?: (key: string, expectedCount: number) => Promise<void>;
    onRefresh?: () => Promise<void>;
    onTogglePin?: (id: string, pinned: boolean) => void;
    onRename?: (id: string, title: string) => Promise<void>;
    onExpand?: (key: string) => void;
    onCollapse?: (key: string) => void;
    onLoadMore?: (key: string) => void;
    loading?: boolean;
  } = {}
) {
  return (
    <WithWorkforceOpen>
      {(open) => (
        <ConversationsSidebar
          workforceOpen={open}
          conversationGroups={makeGroupsProp({
            groups: props.groups ?? [],
            expanded: new Set(props.expanded ?? []),
            loading: props.loading ?? false,
            onExpand: props.onExpand ?? noop,
            onCollapse: props.onCollapse ?? noop,
            onLoadMore: props.onLoadMore ?? noop,
            onRefresh: props.onRefresh ?? (async () => {}),
          })}
          selectedId={props.selectedId ?? null}
          onSelect={props.onSelect ?? noop}
          onNew={noop}
          onDelete={props.onDelete ?? noop}
          onDeleteGroup={props.onDeleteGroup ?? (async () => {})}
          onTogglePin={props.onTogglePin ?? noop}
          onRename={props.onRename ?? (async () => {})}
          collapsed={false}
          onToggleCollapse={noop}
          personas={props.personas ?? [ANALYST, PLANNER]}
          skills={[]}
          skillsLoading={false}
          showTools={false}
          defaultExpandedPersonaId={props.defaultExpandedPersonaId ?? null}
          onLoadSkill={noop}
          onTeachSkill={noop}
          onNewAutomation={noop}
          onOpenAutomation={noop}
          client={null}
          historyRefreshToken={0}
          onOpenHistoryConversation={noop}
          onOpenHistoryRunInstance={noop}
        />
      )}
    </WithWorkforceOpen>
  );
}

function renderSidebar(...args: Parameters<typeof sidebarElement>) {
  return render(sidebarElement(...args));
}

function personaGroup(persona: EmployeePersona, titles: string[], extra = {}) {
  return makeGroup({
    key: `p:${persona.id}`,
    kind: "persona",
    name: persona.name,
    persona_ids: [persona.id],
    conversations: titles.map((title, i) => makeConversation({ id: `${persona.id}-${i}`, title })),
    ...extra,
  });
}

describe("ConversationsSidebar — persona-partitioned conversations", () => {
  // The card's History is collapsed by default; these tests read its rows.
  beforeEach(() => openPersonaHistory(ANALYST.id, PLANNER.id));

  it("has no flat conversation list, no sidebar-wide empty line and no global delete-all", () => {
    renderSidebar({ groups: [personaGroup(ANALYST, ["Tax question"])] });

    for (const label of ["Automations", "Pinned", "Conversations"]) {
      expect(screen.queryByText(label)).not.toBeInTheDocument();
    }
    expect(screen.queryByText("No conversations yet.")).not.toBeInTheDocument();
    expect(screen.queryByText("Delete all conversations")).not.toBeInTheDocument();
    // Collapsed persona card: its conversations are not listed until it opens.
    expect(screen.queryByText("Tax question")).not.toBeInTheDocument();
  });

  it("lists a persona's conversations in its expanded card, each once, and keeps the per-group empty line", () => {
    renderSidebar({
      groups: [personaGroup(ANALYST, ["Tax question", "Invoices"])],
      defaultExpandedPersonaId: ANALYST.id,
    });

    expect(screen.getAllByText("Tax question")).toHaveLength(1);
    expect(screen.getAllByText("Invoices")).toHaveLength(1);
  });

  it("shows the per-group empty line for a persona without conversations", () => {
    renderSidebar({ groups: [], defaultExpandedPersonaId: PLANNER.id });
    expect(screen.getByText("No conversations with this persona yet.")).toBeInTheDocument();
  });

  it("renders a combined group named for its personas after the persona cards, and opens it", async () => {
    const user = userEvent.setup();
    const combined = makeGroup({
      key: "c:p-acc,p-org",
      kind: "combined",
      name: "Analyst & Planner",
      persona_ids: [ANALYST.id, PLANNER.id],
      conversations: [makeConversation({ id: "both-1", title: "Plan the audit" })],
    });
    renderSidebar({ groups: [combined] });

    const rows = screen
      .getAllByRole("button", { name: /^Expand (persona|group) / })
      .map((b) => b.getAttribute("aria-label"));
    expect(rows).toEqual([
      "Expand persona Analyst",
      "Expand persona Planner",
      "Expand group Analyst & Planner",
    ]);
    // A combined group has no Skills or Automations sub-lists.
    await user.click(screen.getByRole("button", { name: "Expand group Analyst & Planner" }));
    expect(screen.getByText("Plan the audit")).toBeInTheDocument();
    expect(screen.queryByText("Skills")).not.toBeInTheDocument();
    expect(screen.queryByText("Running")).not.toBeInTheDocument();
  });

  it("lists 'Other conversations' last, and opening one calls onSelect", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const other = makeGroup({
      conversations: [makeConversation({ id: "legacy-1", title: "Old chat" })],
    });
    renderSidebar({ groups: [personaGroup(ANALYST, ["Tax"]), other], onSelect });

    const labels = screen
      .getAllByRole("button", { name: /^Expand (persona|group) / })
      .map((b) => b.getAttribute("aria-label"));
    expect(labels.at(-1)).toBe("Expand group Other conversations");
    await user.click(screen.getByRole("button", { name: "Expand group Other conversations" }));
    await user.click(screen.getByText("Old chat"));
    expect(onSelect).toHaveBeenCalledExactlyOnceWith("legacy-1");
  });

  it("opens the group of the open conversation by itself when no persona card owns it", () => {
    const other = makeGroup({
      conversations: [makeConversation({ id: "legacy-1", title: "Old chat" })],
    });
    renderSidebar({ groups: [other], selectedId: "legacy-1" });
    expect(screen.getByText("Old chat")).toBeInTheDocument();
  });

  it("does not render an 'Other conversations' group when there is none", () => {
    renderSidebar({ groups: [personaGroup(ANALYST, ["Tax"])] });
    expect(screen.queryByText("Other conversations")).not.toBeInTheDocument();
  });

  it("renders a pinned row with its star and a run log (here a dormant automation's, in Other) with an automation icon", () => {
    const group = makeGroup({
      conversations: [
        makeConversation({ id: "pin", title: "Pinned chat", pinned: true }),
        makeConversation({
          id: "log",
          title: "Daily digest",
          automation_id: "auto-1",
          is_monitoring: true,
        }),
      ],
      total: 2,
    });
    renderSidebar({ groups: [group], selectedId: "log" });

    expect(screen.getByRole("button", { name: "Unpin conversation" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Automation run log" })).toBeInTheDocument();
    expect(screen.getAllByRole("img", { name: /Automation/ })).toHaveLength(1);
  });

  it("pin and delete live on each row: pin calls onTogglePin, delete confirms then calls onDelete", async () => {
    const user = userEvent.setup();
    const onTogglePin = vi.fn();
    const onDelete = vi.fn();
    renderSidebar({
      groups: [personaGroup(ANALYST, ["Tax question"])],
      defaultExpandedPersonaId: ANALYST.id,
      onTogglePin,
      onDelete,
    });

    // fireEvent, not user.hover/click: user-event's pointer move fires a
    // mouseout without a relatedTarget, which collapses the row's hover state
    // (and with it the pin/delete buttons) before the click lands.
    fireEvent.mouseEnter(screen.getByText("Tax question"));
    fireEvent.click(screen.getByRole("button", { name: "Pin conversation" }));
    expect(onTogglePin).toHaveBeenCalledExactlyOnceWith("p-acc-0", true);

    fireEvent.click(screen.getByRole("button", { name: "Delete conversation" }));
    expect(onDelete).not.toHaveBeenCalled(); // confirm first
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /^Delete/ }));
    expect(onDelete).toHaveBeenCalledExactlyOnceWith("p-acc-0");
  });

  it("the group delete-all icon names the group and the count, and deletes only after typing DELETE", async () => {
    const user = userEvent.setup();
    const onDeleteGroup = vi.fn().mockResolvedValue(undefined);
    const group = personaGroup(ANALYST, ["A", "B", "C"], { deletable_count: 2 });
    renderSidebar({ groups: [group], defaultExpandedPersonaId: ANALYST.id, onDeleteGroup });

    await user.click(screen.getByRole("button", { name: "Delete all conversations in Analyst" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("2 conversations in Analyst");
    // A persona group also keeps its automation result threads.
    expect(dialog.textContent).toContain(
      "automation run logs, and automation result threads, are kept"
    );

    await user.type(within(dialog).getByPlaceholderText("Type DELETE"), "DELETE");
    await user.click(within(dialog).getByRole("button", { name: "Delete all" }));
    expect(onDeleteGroup).toHaveBeenCalledExactlyOnceWith("p:p-acc", 2);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("hides the group delete-all icon when nothing in the group can be deleted", () => {
    const group = personaGroup(ANALYST, ["Pinned only"], { deletable_count: 0 });
    renderSidebar({ groups: [group], defaultExpandedPersonaId: ANALYST.id });
    expect(
      screen.queryByRole("button", { name: /Delete all conversations in/ })
    ).not.toBeInTheDocument();
  });

  it("collapsed shows the first 10 and 'Show all'; expanded shows every loaded row with 'Show less'", async () => {
    const user = userEvent.setup();
    const onExpand = vi.fn();
    const onCollapse = vi.fn();
    const titles = Array.from({ length: 12 }, (_, i) => `Chat ${i + 1}`);
    const group = personaGroup(ANALYST, titles, { total: 12 });

    const { unmount } = renderSidebar({
      groups: [group],
      defaultExpandedPersonaId: ANALYST.id,
      onExpand,
    });
    expect(screen.getByText("Chat 10")).toBeInTheDocument();
    expect(screen.queryByText("Chat 11")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show all" }));
    expect(onExpand).toHaveBeenCalledExactlyOnceWith("p:p-acc");
    unmount();

    renderSidebar({
      groups: [group],
      expanded: ["p:p-acc"],
      defaultExpandedPersonaId: ANALYST.id,
      onCollapse,
    });
    expect(screen.getByText("Chat 12")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show all" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show less" }));
    expect(onCollapse).toHaveBeenCalledExactlyOnceWith("p:p-acc");
  });

  it("a group with more pages than loaded shows 'Show all' even when 10 or fewer are loaded", () => {
    const group = personaGroup(ANALYST, ["Only loaded"], { total: 60, next_cursor: "cur" });
    renderSidebar({ groups: [group], defaultExpandedPersonaId: ANALYST.id });
    expect(screen.getByRole("button", { name: "Show all" })).toBeInTheDocument();
  });

  it("expanded with more to load: scrolling the sentinel into view asks for the next page", () => {
    const observed: { cb: IntersectionObserverCallback }[] = [];
    class FakeObserver {
      constructor(cb: IntersectionObserverCallback) {
        observed.push({ cb });
      }
      observe() {}
      disconnect() {}
      unobserve() {}
      takeRecords() {
        return [];
      }
    }
    vi.stubGlobal("IntersectionObserver", FakeObserver);
    try {
      const onLoadMore = vi.fn();
      const group = personaGroup(ANALYST, ["Loaded"], { total: 60, next_cursor: "cur" });
      renderSidebar({
        groups: [group],
        expanded: ["p:p-acc"],
        defaultExpandedPersonaId: ANALYST.id,
        onLoadMore,
      });

      expect(screen.getByTestId("group-load-more")).toBeInTheDocument();
      observed[0].cb(
        [{ isIntersecting: true } as IntersectionObserverEntry],
        {} as IntersectionObserver
      );
      expect(onLoadMore).toHaveBeenCalledExactlyOnceWith("p:p-acc");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("an exhausted expanded group has no load sentinel", () => {
    const group = personaGroup(
      ANALYST,
      Array.from({ length: 12 }, (_, i) => `C${i}`)
    );
    renderSidebar({
      groups: [group],
      expanded: ["p:p-acc"],
      defaultExpandedPersonaId: ANALYST.id,
    });
    expect(screen.queryByTestId("group-load-more")).not.toBeInTheDocument();
  });

  it("a failed group delete keeps the dialog open with an inline error", async () => {
    const user = userEvent.setup();
    const onDeleteGroup = vi.fn().mockRejectedValue(new Error("boom"));
    renderSidebar({
      groups: [personaGroup(ANALYST, ["A", "B"], { deletable_count: 2 })],
      defaultExpandedPersonaId: ANALYST.id,
      onDeleteGroup,
    });
    await user.click(screen.getByRole("button", { name: "Delete all conversations in Analyst" }));
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByPlaceholderText("Type DELETE"), "DELETE");
    await user.click(within(dialog).getByRole("button", { name: "Delete all" }));

    expect(
      await within(screen.getByRole("dialog")).findByTestId("confirm-modal-error")
    ).toBeTruthy();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("a 409 (the group changed) refreshes the groups and asks again with the new count", async () => {
    const user = userEvent.setup();
    const onDeleteGroup = vi.fn().mockRejectedValue(new ApiError(409, "The group changed"));
    const onRefresh = vi.fn().mockResolvedValue(undefined);
    const props = {
      defaultExpandedPersonaId: ANALYST.id,
      onDeleteGroup,
      onRefresh,
    };
    const { rerender } = renderSidebar({
      groups: [personaGroup(ANALYST, ["A", "B"], { deletable_count: 2 })],
      ...props,
    });
    await user.click(screen.getByRole("button", { name: "Delete all conversations in Analyst" }));
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByPlaceholderText("Type DELETE"), "DELETE");
    await user.click(within(dialog).getByRole("button", { name: "Delete all" }));
    await waitFor(() => expect(onRefresh).toHaveBeenCalledTimes(1));

    // The refreshed group now has one more to delete: the dialog shows it.
    rerender(
      sidebarElement({
        groups: [personaGroup(ANALYST, ["A", "B", "C"], { deletable_count: 3 })],
        ...props,
      })
    );
    const again = screen.getByRole("dialog");
    expect(again.textContent).toContain("3 conversations in Analyst");
    expect(again.textContent).toContain("This group changed");
  });

  it("a combined group shows stacked persona avatars, named for the group", () => {
    const combined = makeGroup({
      key: "c:p-acc,p-org",
      kind: "combined",
      name: "Analyst & Planner",
      persona_ids: [ANALYST.id, PLANNER.id],
      conversations: [makeConversation({ id: "x", title: "X" })],
    });
    renderSidebar({ groups: [combined] });
    expect(screen.getByRole("img", { name: "Analyst & Planner" })).toBeInTheDocument();
  });
});
