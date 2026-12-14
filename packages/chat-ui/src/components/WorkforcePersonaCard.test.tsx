/**
 * WorkforcePersonaCard: the four toggles in order
 * (Recent conversations, Automations, Skills, Tools), each header's + (a
 * separate, named button), Recent conversations without delivery threads or an
 * inner label, the Automations blocks (the name always opens the page; up to 3
 * deduped thread rows, selected when open; a thread-less run opens the page),
 * Skills without a fold (personal first), per-persona
 * section memory, Tools last, and the aggregate dot in the header.
 */
import type { EmployeeSkill } from "@collhive/chat-core";
import type { ConversationSummary, EmployeePersona } from "@collhive/types";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSetting } from "../localUserSettings";
import { makeConversation, makeGroup, makeView } from "../testing/conversationGroups";
import WorkforcePersonaCard from "./WorkforcePersonaCard";

const persona: EmployeePersona = {
  id: "persona-1",
  name: "Finance Assistant",
  description: null,
  icon_url: null,
};

function makeSkill(displayName: string, personal = false): EmployeeSkill {
  return {
    id: displayName,
    name: displayName.toLowerCase().replace(/\s+/g, "-"),
    display_name: displayName,
    description: null,
    personal,
    tools: [],
  };
}

/**
 * `EmployeeSkill.personal` is `personal?: boolean` — an
 * OPTIONAL field, genuinely absent on the wire in some shape, not merely
 * `false`. `makeSkill` always sets a real boolean; this constructs a
 * skill where the KEY itself is missing, matching the type the
 * comparator must actually handle. Pass `personal: true` to build the
 * genuinely-personal skill the bug is about (the original repro
 * has the field OMITTED on the LIBRARY skills, not on the personal one
 * — omitting it on a personal one too would just make it a non-personal
 * skill, not exercise the bug).
 */
function makeSkillWithPersonalFieldAbsent(displayName: string, personal = false): EmployeeSkill {
  const skill = makeSkill(displayName, personal);
  const { personal: _personal, ...rest } = skill;
  return rest as EmployeeSkill;
}

beforeEach(() => window.localStorage.clear());
afterEach(() => vi.useRealTimers());

function personaView(
  conversations: ConversationSummary[],
  extra: {
    total?: number;
    delivery_count?: number;
    run_log_count?: number;
    selectedId?: string | null;
  } = {}
) {
  return makeView({
    selectedId: extra.selectedId ?? null,
    groups: [
      makeGroup({
        key: "p:persona-1",
        kind: "persona",
        name: "Finance Assistant",
        persona_ids: ["persona-1"],
        conversations,
        total: extra.total ?? conversations.length,
        delivery_count: extra.delivery_count ?? 0,
        run_log_count: extra.run_log_count ?? 0,
      }),
    ],
  });
}

const handlers = () => ({
  onTeachSkill: vi.fn(),
  onNewAutomation: vi.fn(),
  onNewChat: vi.fn(),
  onOpenAutomation: vi.fn(),
  onOpenHistoryConversation: vi.fn(),
});

function renderCard(
  skills: EmployeeSkill[],
  personaOverride: EmployeePersona = persona,
  {
    showTools = true,
    onCollapse = vi.fn(),
    view = makeView(),
    client = null,
    on = handlers(),
  }: {
    showTools?: boolean;
    onCollapse?: () => void;
    view?: ReturnType<typeof makeView>;
    client?: Parameters<typeof WorkforcePersonaCard>[0]["client"];
    on?: ReturnType<typeof handlers>;
  } = {}
) {
  return render(
    <WorkforcePersonaCard
      persona={personaOverride}
      skills={skills}
      skillsLoading={false}
      onLoadSkill={vi.fn()}
      onEditSkill={vi.fn()}
      onTeachSkill={on.onTeachSkill}
      onNewAutomation={on.onNewAutomation}
      onNewChat={on.onNewChat}
      onOpenAutomation={on.onOpenAutomation}
      client={client}
      conversationView={view}
      historyRefreshToken={0}
      onOpenHistoryConversation={on.onOpenHistoryConversation}
      showTools={showTools}
      onCollapse={onCollapse}
    />
  );
}

describe("WorkforcePersonaCard — Skills (no fold)", () => {
  it("shows every skill, with no '+ N more'", () => {
    const skills = ["Alpha", "Bravo", "Charlie", "Delta", "Echo"].map((n) => makeSkill(n));
    renderCard(skills);
    for (const name of ["Alpha", "Bravo", "Charlie", "Delta", "Echo"]) {
      expect(screen.getByText(name)).toBeVisible();
    }
    expect(screen.queryByText(/\+ \d+ more/)).not.toBeInTheDocument();
  });

  it("lists personal skills first, whatever order they arrive in", () => {
    const skills = [
      makeSkill("Alpha"),
      makeSkill("Bravo"),
      makeSkill("Charlie"),
      makeSkill("Delta"),
      makeSkill("My Taught Skill", true),
    ];
    renderCard(skills);
    const names = within(screen.getByTestId("workforce-skills-list"))
      .getAllByText(/^(Alpha|Bravo|Charlie|Delta|My Taught Skill)$/)
      .map((n) => n.textContent);
    expect(names[0]).toBe("My Taught Skill");
    expect(names).toEqual(["My Taught Skill", "Alpha", "Bravo", "Charlie", "Delta"]);
  });

  // `Number(b.personal) - Number(a.personal)` is NaN when
  // `personal` is absent (an optional field), which `sort` coerces to +0, so
  // no reordering happened and the personal skill stayed where it was.
  it("still puts a personal skill first when OTHER skills have `personal` entirely absent", () => {
    const skills = [
      makeSkillWithPersonalFieldAbsent("Library One"),
      makeSkillWithPersonalFieldAbsent("Library Two"),
      makeSkillWithPersonalFieldAbsent("Library Three"),
      makeSkillWithPersonalFieldAbsent("Library Four"),
      makeSkill("My Taught Skill", true),
    ];
    renderCard(skills);
    const names = within(screen.getByTestId("workforce-skills-list"))
      .getAllByText(/^(Library|My Taught)/)
      .map((n) => n.textContent);
    expect(names[0]).toBe("My Taught Skill");
  });

  it("is open by default; its header counts the skills and says how to invoke them", () => {
    renderCard([makeSkill("Alpha"), makeSkill("Bravo")]);
    const toggle = screen.getByTestId("workforce-skills-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle.textContent).toContain("Skills");
    expect(toggle.textContent).toContain("2");
    expect(toggle.textContent).toContain("invoke with /");
  });

  it("has no '+ Teach a skill' or '+ New automation' row any more", () => {
    renderCard([makeSkill("Alpha")]);
    expect(screen.queryByText("+ Teach a skill")).not.toBeInTheDocument();
    expect(screen.queryByText("+ New automation")).not.toBeInTheDocument();
  });
});

describe("WorkforcePersonaCard — collapsible Tools", () => {
  const withTools: EmployeePersona = {
    ...persona,
    servers: [
      {
        mcp_server_id: "s1",
        display_name: "CRM",
        tools: [{ name: "lookup", description: null, restricted: false }],
      },
    ],
  };

  it("starts with the Tools list collapsed and expands it from the chevron button", async () => {
    window.localStorage.clear();
    renderCard([], withTools);
    const toggle = screen.getByRole("button", { name: /tools/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("workforce-tools-list")).not.toBeVisible();
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("workforce-tools-list")).toBeVisible();
    expect(screen.getByText("lookup")).toBeVisible();
  });
});

const withAutomations: EmployeePersona = {
  ...persona,
  automations: [
    {
      id: "i1",
      blueprint_id: "b1",
      display_name: "Daily Digest",
      enabled: true,
      status: "active",
      next_run_at: null,
    },
    {
      id: "i2",
      blueprint_id: "b2",
      display_name: "Weekly Report",
      enabled: true,
      status: "active",
      next_run_at: null,
    },
  ],
};

type Run = {
  id: string;
  automation_id: string;
  display_name: string;
  status: string;
  started_at: string;
  conversation_id?: string | null;
  cut_off_steps?: number;
};

function historyClient(runs: Run[]) {
  return {
    getPersonaHistory: vi.fn().mockResolvedValue({ runs }),
  } as unknown as Parameters<typeof WorkforcePersonaCard>[0]["client"];
}

const run = (over: Partial<Run> & { id: string }): Run => ({
  automation_id: "b1",
  display_name: "Daily Digest",
  status: "success",
  started_at: "2026-10-27T09:00:00Z",
  conversation_id: null,
  ...over,
});

describe("WorkforcePersonaCard — order and headers", () => {
  it("runs top to bottom: header, Recent conversations, Automations, Skills, Tools", () => {
    const full: EmployeePersona = {
      ...withAutomations,
      servers: [
        {
          mcp_server_id: "s1",
          display_name: "CRM",
          tools: [{ name: "lookup", description: null, restricted: false }],
        },
      ],
    };
    renderCard([makeSkill("Alpha")], full, { client: historyClient([]) });
    const marks = [
      screen.getByRole("button", { name: "Collapse persona Finance Assistant" }),
      screen.getByTestId("workforce-recent"),
      screen.getByTestId("workforce-automations"),
      screen.getByTestId("workforce-skills"),
      screen.getByTestId("workforce-tools"),
    ];
    for (let i = 1; i < marks.length; i++) {
      expect(
        marks[i - 1].compareDocumentPosition(marks[i]) & Node.DOCUMENT_POSITION_FOLLOWING,
        `section ${i} follows section ${i - 1}`
      ).toBeTruthy();
    }
    for (const gone of ["Recent runs", "History", "Automations running", "Recent"]) {
      expect(screen.queryByText(new RegExp(`^${gone}$`))).not.toBeInTheDocument();
    }
    expect(screen.getByTestId("workforce-recent-toggle").textContent).toContain(
      "Recent conversations"
    );
    expect(screen.getByTestId("workforce-automations-toggle").textContent).toContain("Automations");
  });

  it("every section but Tools is open by default, with aria-expanded/controls", () => {
    renderCard([makeSkill("Alpha")], persona, { client: historyClient([]) });
    for (const id of ["workforce-recent", "workforce-automations", "workforce-skills"]) {
      const toggle = screen.getByTestId(`${id}-toggle`);
      const list = screen.getByTestId(`${id}-list`);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      expect(toggle).toHaveAttribute("aria-controls", list.id);
      expect(list.hidden).toBe(false);
    }
  });

  it("omits Tools unless showTools and servers", () => {
    renderCard([makeSkill("Alpha")], persona, { showTools: true });
    expect(screen.queryByTestId("workforce-tools")).not.toBeInTheDocument();
  });
});

describe("WorkforcePersonaCard — the + buttons", () => {
  it("each + is a named button apart from its toggle, and clicking it neither collapses nor expands", async () => {
    const user = userEvent.setup();
    const on = handlers();
    renderCard([makeSkill("Alpha")], persona, { on, client: historyClient([]) });
    const cases = [
      ["New chat with Finance Assistant", "workforce-recent", on.onNewChat],
      ["New automation on Finance Assistant", "workforce-automations", on.onNewAutomation],
      ["Teach Finance Assistant a skill", "workforce-skills", on.onTeachSkill],
    ] as const;
    for (const [name, id, spy] of cases) {
      const plus = screen.getByRole("button", { name });
      expect(plus).not.toBe(screen.getByTestId(`${id}-toggle`));
      expect(screen.getByTestId(`${id}-toggle`)).not.toContainElement(plus);
      await user.click(plus);
      expect(spy).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId(`${id}-toggle`)).toHaveAttribute("aria-expanded", "true");
    }
  });

  it("they stay visible with the sections collapsed", async () => {
    const user = userEvent.setup();
    renderCard([], persona, { client: historyClient([]) });
    for (const id of ["workforce-recent", "workforce-automations", "workforce-skills"]) {
      await user.click(screen.getByTestId(`${id}-toggle`));
      expect(screen.getByTestId(`${id}-action`)).toBeVisible();
    }
  });
});

describe("WorkforcePersonaCard — Recent conversations", () => {
  it("lists the group's conversations with no inner label, delivery threads excluded", () => {
    const view = personaView(
      [
        makeConversation({ id: "c1", title: "Plain chat" }),
        makeConversation({
          id: "d1",
          title: "Digest thread",
          automation_id: "b1",
          automation_run_id: "r1",
        }),
        makeConversation({
          id: "log",
          title: "Digest log",
          automation_id: "b1",
          is_monitoring: true,
        }),
      ],
      { delivery_count: 1, run_log_count: 1, total: 3 }
    );
    renderCard([], persona, { view });
    const list = within(screen.getByTestId("workforce-recent-list"));
    expect(list.getByText("Plain chat")).toBeVisible();
    expect(list.queryByText("Digest log")).not.toBeInTheDocument();
    expect(list.queryByText("Digest thread")).not.toBeInTheDocument();
    expect(list.queryByText("Earlier")).not.toBeInTheDocument();
    expect(list.queryByText("Recent conversations")).not.toBeInTheDocument();
  });

  it("counts the group's total minus its delivery threads", () => {
    const view = personaView([makeConversation({ id: "c1" })], { total: 9, delivery_count: 4 });
    renderCard([], persona, { view });
    expect(screen.getByTestId("workforce-recent-toggle").textContent).toContain("5");
  });

  it("'Show all' appears only when non-delivery conversations are unlisted", () => {
    const rows = Array.from({ length: 10 }, (_, i) => makeConversation({ id: `c${i}` }));
    const first = renderCard([], persona, {
      view: personaView(rows, { total: 14, delivery_count: 4 }),
    });
    expect(screen.queryByRole("button", { name: "Show all" })).not.toBeInTheDocument();
    first.unmount();
    renderCard([], persona, {
      view: personaView(rows, { total: 15, delivery_count: 4 }),
    });
    expect(screen.getByRole("button", { name: "Show all" })).toBeInTheDocument();
  });

  it("selecting a row calls the view's onSelect", async () => {
    const view = personaView([makeConversation({ id: "c1", title: "Plain chat" })]);
    renderCard([], persona, { view });
    await userEvent.click(screen.getByText("Plain chat"));
    expect(view.onSelect).toHaveBeenCalledWith("c1");
  });

  it("says so when there are none", () => {
    renderCard([], persona, { view: personaView([]) });
    expect(screen.getByText("No conversations with this persona yet.")).toBeVisible();
  });
});

describe("WorkforcePersonaCard — Automations", () => {
  it("with none: 'No automations yet.' and the +", () => {
    renderCard([], persona, { client: historyClient([]) });
    expect(screen.getByText("No automations yet.")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "New automation on Finance Assistant" })
    ).toBeVisible();
  });

  it("one block per automation; its name opens the page even when its thread is the open conversation", async () => {
    const on = handlers();
    const view = personaView([], { selectedId: "t1" });
    renderCard([], withAutomations, {
      on,
      view,
      client: historyClient([run({ id: "r1", conversation_id: "t1" })]),
    });
    expect(await screen.findByTestId("automation-thread-row")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: /^Open automation Daily Digest/ }));
    expect(on.onOpenAutomation).toHaveBeenCalledWith(
      expect.objectContaining({ blueprint_id: "b1" })
    );
    expect(on.onOpenHistoryConversation).not.toHaveBeenCalled();
  });

  it("a thread row opens its thread, is labelled by its last run, deduped, and selected when open", async () => {
    const on = handlers();
    const runs = [
      run({ id: "r2", conversation_id: "t1", started_at: "2026-10-27T09:00:00Z" }),
      run({ id: "r1", conversation_id: "t1", status: "error", started_at: "2026-10-26T09:00:00Z" }),
    ];
    const first = renderCard([], withAutomations, {
      on,
      view: personaView([], { selectedId: null }),
      client: historyClient(runs),
    });
    const rows = await screen.findAllByTestId("automation-thread-row");
    // The same conversation delivered twice: one row, labelled by the newest run.
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAccessibleName(/Open the thread of Daily Digest from .*succeeded/);
    expect(rows[0]).not.toHaveAttribute("aria-current");
    await userEvent.click(rows[0]);
    expect(on.onOpenHistoryConversation).toHaveBeenCalledWith("t1");
    first.unmount();
    renderCard([], withAutomations, {
      view: personaView([], { selectedId: "t1" }),
      client: historyClient(runs),
    });
    expect(await screen.findByTestId("automation-thread-row")).toHaveAttribute(
      "aria-current",
      "true"
    );
  });

  it("lists at most 3 distinct threads per automation, newest first, each automation under its own name", async () => {
    const runs = [
      run({ id: "r5", conversation_id: "t5", started_at: "2026-10-27T05:00:00Z" }),
      run({ id: "r4", conversation_id: "t4", started_at: "2026-10-27T04:00:00Z" }),
      run({ id: "r3", conversation_id: "t3", started_at: "2026-10-27T03:00:00Z" }),
      run({ id: "r2", conversation_id: "t2", started_at: "2026-10-27T02:00:00Z" }),
      run({
        id: "w1",
        automation_id: "b2",
        display_name: "Weekly Report",
        conversation_id: "tw",
        started_at: "2026-10-20T02:00:00Z",
      }),
    ];
    renderCard([], withAutomations, { client: historyClient(runs) });
    await screen.findAllByTestId("automation-thread-row");
    const blocks = screen.getAllByTestId("workforce-automation");
    const digest = within(blocks[0]).getAllByTestId("automation-thread-row");
    expect(digest).toHaveLength(3);
    expect(within(blocks[1]).getAllByTestId("automation-thread-row")).toHaveLength(1);
    const labels = digest.map((r) => r.getAttribute("aria-label") ?? "");
    const times = labels.map((l) => /· (\d\d:\d\d)/.exec(l)?.[1]);
    expect([...times].sort().reverse()).toEqual(times);
  });

  it("with several automations, each lists its own threads (a busy one does not hide the rest)", async () => {
    const four: EmployeePersona = {
      ...persona,
      automations: ["b1", "b2", "b3", "b4"].map((b, i) => ({
        id: `i${i}`,
        blueprint_id: b,
        display_name: `Automation ${i + 1}`,
        enabled: true,
        status: "active",
        next_run_at: null,
      })),
    };
    const runs = [
      ...[0, 1, 2, 3, 4].map((n) =>
        run({
          id: `busy${n}`,
          automation_id: "b1",
          display_name: "Automation 1",
          conversation_id: `tb${n}`,
          started_at: `2026-10-27T10:0${9 - n}:00Z`,
        })
      ),
      run({
        id: "q2",
        automation_id: "b2",
        conversation_id: "t2",
        started_at: "2026-10-20T09:00:00Z",
      }),
      run({
        id: "q3",
        automation_id: "b3",
        conversation_id: "t3",
        started_at: "2026-10-19T09:00:00Z",
      }),
      run({ id: "q4", automation_id: "b4", status: "error", started_at: "2026-10-18T09:00:00Z" }),
    ];
    renderCard([], four, { client: historyClient(runs) });
    await screen.findAllByTestId("automation-thread-row");
    const blocks = screen.getAllByTestId("workforce-automation");
    expect(blocks).toHaveLength(4);
    expect(within(blocks[0]).getAllByTestId("automation-thread-row")).toHaveLength(3);
    expect(within(blocks[1]).getAllByTestId("automation-thread-row")).toHaveLength(1);
    expect(within(blocks[2]).getAllByTestId("automation-thread-row")).toHaveLength(1);
    expect(within(blocks[3]).getAllByTestId("automation-run-row")).toHaveLength(1);
  });

  it("a delivery that arrives while the card is open refetches the history and its thread row appears", async () => {
    const t1 = makeConversation({ id: "t1", automation_run_id: "r1", automation_id: "b1" });
    const t2 = makeConversation({
      id: "t2",
      automation_run_id: "r2",
      automation_id: "b1",
      activity: "ready",
    });
    const getPersonaHistory = vi
      .fn()
      .mockResolvedValueOnce({ runs: [run({ id: "r1", conversation_id: "t1" })] })
      .mockResolvedValue({
        runs: [
          run({ id: "r2", conversation_id: "t2", started_at: "2026-10-27T10:00:00Z" }),
          run({ id: "r1", conversation_id: "t1" }),
        ],
      });
    const client = { getPersonaHistory } as unknown as Parameters<
      typeof WorkforcePersonaCard
    >[0]["client"];
    const card = (view: ReturnType<typeof makeView>) => (
      <WorkforcePersonaCard
        persona={withAutomations}
        skills={[]}
        skillsLoading={false}
        onLoadSkill={vi.fn()}
        onEditSkill={vi.fn()}
        onTeachSkill={vi.fn()}
        onNewAutomation={vi.fn()}
        onNewChat={vi.fn()}
        onOpenAutomation={vi.fn()}
        client={client}
        conversationView={view}
        historyRefreshToken={0}
        onOpenHistoryConversation={vi.fn()}
        showTools={false}
        onCollapse={vi.fn()}
      />
    );
    const { rerender } = render(card(personaView([t1], { delivery_count: 1 })));
    expect(await screen.findAllByTestId("automation-thread-row")).toHaveLength(1);
    expect(getPersonaHistory).toHaveBeenCalledTimes(1);

    // The groups refetch brings a new delivery row (a scheduled run delivered).
    rerender(card(personaView([t2, t1], { delivery_count: 2 })));
    await waitFor(() => expect(screen.getAllByTestId("automation-thread-row")).toHaveLength(2));
    expect(getPersonaHistory).toHaveBeenCalledTimes(2);

    // The same rows again (a plain re-render, or a dot change) do not refetch.
    rerender(card(personaView([{ ...t2, activity: null }, t1], { delivery_count: 2 })));
    await act(async () => {});
    expect(getPersonaHistory).toHaveBeenCalledTimes(2);
  });

  it("a run with no thread is a row that opens the automation's page; a cut-off run says so", async () => {
    const on = handlers();
    renderCard([], withAutomations, {
      on,
      client: historyClient([run({ id: "r1", status: "error", cut_off_steps: 1 })]),
    });
    const row = await screen.findByTestId("automation-run-row");
    expect(row).toHaveAccessibleName(/failed, cut off, left no thread/);
    await userEvent.click(row);
    expect(on.onOpenAutomation).toHaveBeenCalledWith(
      expect.objectContaining({ blueprint_id: "b1" })
    );
    expect(on.onOpenHistoryConversation).not.toHaveBeenCalled();
  });

  it("a thread row shows its conversation's own dot", async () => {
    const view = personaView(
      [makeConversation({ id: "t1", activity: "busy", automation_run_id: "r1" })],
      { delivery_count: 1 }
    );
    renderCard([], withAutomations, {
      view,
      client: historyClient([run({ id: "r1", conversation_id: "t1" })]),
    });
    const row = await screen.findByTestId("automation-thread-row");
    expect(within(row).getByRole("img", { name: /Working/ })).toHaveAttribute(
      "data-activity",
      "busy"
    );
  });

  describe("Run log row", () => {
    const withLog: EmployeePersona = {
      ...withAutomations,
      automations: [
        { ...(withAutomations.automations ?? [])[0], run_log_conversation_id: "log1" },
        (withAutomations.automations ?? [])[1],
      ],
    };

    it("is the last row under an automation that has one, outside the 3-thread cap, and only there", async () => {
      const threads = [1, 2, 3, 4].map((n) =>
        makeConversation({ id: `t${n}`, automation_run_id: `r${n}` })
      );
      renderCard([], withLog, {
        view: personaView(
          [...threads, makeConversation({ id: "log1", is_monitoring: true, automation_id: "b1" })],
          { delivery_count: 4, total: 5 }
        ),
        client: historyClient(
          [1, 2, 3, 4].map((n) =>
            run({
              id: `r${n}`,
              conversation_id: `t${n}`,
              started_at: `2026-10-2${n}T09:00:00Z`,
            })
          )
        ),
      });
      await screen.findAllByTestId("automation-thread-row");
      const blocks = screen.getAllByTestId("workforce-automation");
      const inFirst = within(blocks[0]);
      expect(inFirst.getAllByTestId("automation-thread-row")).toHaveLength(3);
      const rows = blocks[0].querySelectorAll("button");
      expect(rows[rows.length - 1]).toBe(inFirst.getByTestId("automation-run-log-row"));
      expect(inFirst.getByTestId("automation-run-log-row")).toHaveTextContent("Run log");
      expect(within(blocks[1]).queryByTestId("automation-run-log-row")).not.toBeInTheDocument();
    });

    it("opens the conversation, shows selected while it is open, and carries its activity dot", async () => {
      const on = handlers();
      const log = makeConversation({
        id: "log1",
        is_monitoring: true,
        automation_id: "b1",
        activity: "busy",
      });
      const { rerender } = renderCard([], withLog, {
        view: personaView([log], { total: 1 }),
        client: historyClient([]),
        on,
      });
      const row = await screen.findByTestId("automation-run-log-row");
      expect(within(row).getByRole("img", { name: /Working/ })).toHaveAttribute(
        "data-activity",
        "busy"
      );
      expect(row).not.toHaveAttribute("aria-current");
      await userEvent.click(row);
      expect(on.onOpenHistoryConversation).toHaveBeenCalledWith("log1");
      rerender(
        <WorkforcePersonaCard
          persona={withLog}
          skills={[]}
          skillsLoading={false}
          onLoadSkill={vi.fn()}
          onEditSkill={vi.fn()}
          onTeachSkill={on.onTeachSkill}
          onNewAutomation={on.onNewAutomation}
          onNewChat={on.onNewChat}
          onOpenAutomation={on.onOpenAutomation}
          client={historyClient([])}
          conversationView={personaView([log], { total: 1, selectedId: "log1" })}
          historyRefreshToken={0}
          onOpenHistoryConversation={on.onOpenHistoryConversation}
          showTools={false}
          onCollapse={vi.fn()}
        />
      );
      expect(screen.getByTestId("automation-run-log-row")).toHaveAttribute("aria-current", "true");
    });

    it("is absent from Recent conversations and its count", () => {
      const view = personaView(
        [
          makeConversation({ id: "c1", title: "Plain chat" }),
          makeConversation({ id: "log1", title: "Digest log", is_monitoring: true }),
        ],
        { total: 3, delivery_count: 1, run_log_count: 1 }
      );
      renderCard([], withLog, { view });
      const list = within(screen.getByTestId("workforce-recent-list"));
      expect(list.getByText("Plain chat")).toBeVisible();
      expect(list.queryByText("Digest log")).not.toBeInTheDocument();
      // 3 total - 1 delivery - 1 run log
      expect(
        within(screen.getByTestId("workforce-recent")).getByRole("button", {
          name: /Recent conversations/,
        })
      ).toHaveTextContent("1");
    });

    it("with STALE personas (a first run just created the log) the group still decides: not in Recent, a Run log row, a matching count", async () => {
      // `persona.automations` has no run_log_conversation_id yet; the groups do have the log.
      const chats = Array.from({ length: 10 }, (_, i) =>
        makeConversation({ id: `c${i}`, title: `Chat ${i}` })
      );
      const log = makeConversation({
        id: "log1",
        title: "Digest log",
        is_monitoring: true,
        automation_id: "b1",
      });
      const on = handlers();
      renderCard([], withAutomations, {
        view: personaView([log, ...chats], { total: 11, run_log_count: 1 }),
        client: historyClient([]),
        on,
      });
      const list = within(screen.getByTestId("workforce-recent-list"));
      expect(list.queryByText("Digest log")).not.toBeInTheDocument();
      expect(list.getByText("Chat 9")).toBeVisible();
      expect(
        within(screen.getByTestId("workforce-recent")).getByRole("button", {
          name: /Recent conversations/,
        })
      ).toHaveTextContent("10");
      const rows = await screen.findAllByTestId("automation-run-log-row");
      expect(rows).toHaveLength(1);
      expect(
        within(screen.getAllByTestId("workforce-automation")[0]).getByTestId(
          "automation-run-log-row"
        )
      ).toBe(rows[0]);
      await userEvent.click(rows[0]);
      expect(on.onOpenHistoryConversation).toHaveBeenCalledWith("log1");
    });
  });

  it("a failed history read shows a retry line, not an empty state", async () => {
    const client = {
      getPersonaHistory: vi.fn().mockRejectedValue(new Error("boom")),
    } as unknown as Parameters<typeof WorkforcePersonaCard>[0]["client"];
    renderCard([], withAutomations, { client });
    expect(await screen.findByText("Couldn't load results.")).toBeVisible();
    expect(screen.getByTestId("history-retry")).toBeVisible();
  });
});

describe("WorkforcePersonaCard — sections remembered per persona", () => {
  const client = () => historyClient([]);

  it("collapse persists per persona as overrides only, and is restored on remount", async () => {
    const user = userEvent.setup();
    const first = renderCard([makeSkill("Alpha")], persona, { client: client() });
    await user.click(screen.getByTestId("workforce-skills-toggle"));
    await user.click(screen.getByTestId("workforce-recent-toggle"));
    expect(screen.getByTestId("workforce-skills-list").hidden).toBe(true);
    expect(getSetting("personaCardSections")).toEqual({
      "persona-1": { skills: false, recent: false },
    });

    first.unmount();
    renderCard([makeSkill("Alpha")], persona, { client: client() });
    expect(screen.getByTestId("workforce-skills-toggle")).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("workforce-recent-toggle")).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("workforce-automations-toggle")).toHaveAttribute(
      "aria-expanded",
      "true"
    );
  });

  it("a different persona gets the defaults", async () => {
    const user = userEvent.setup();
    const first = renderCard([], persona, { client: client() });
    await user.click(screen.getByTestId("workforce-automations-toggle"));
    first.unmount();
    renderCard([], { ...persona, id: "persona-2" }, { client: client() });
    expect(screen.getByTestId("workforce-automations-toggle")).toHaveAttribute(
      "aria-expanded",
      "true"
    );
  });

  it("toggling back to the default stores nothing", async () => {
    const user = userEvent.setup();
    renderCard([], persona, { client: client() });
    await user.click(screen.getByTestId("workforce-skills-toggle"));
    await user.click(screen.getByTestId("workforce-skills-toggle"));
    expect(getSetting("personaCardSections")).toBeUndefined();
  });

  it("treats a corrupt stored value, and a legacy key, as the default", () => {
    window.localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({
        personaCardSections: { "persona-1": { skills: "no", recent: 7, history: true } },
      })
    );
    renderCard([], persona, { client: client() });
    expect(screen.getByTestId("workforce-skills-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("workforce-recent-toggle")).toHaveAttribute("aria-expanded", "true");
  });

  it("leaves Tools on its own setting", async () => {
    const withTools: EmployeePersona = {
      ...persona,
      servers: [{ mcp_server_id: "s1", display_name: "CRM", tools: [] }],
    };
    renderCard([], withTools);
    await userEvent.click(screen.getByTestId("workforce-tools-toggle"));
    expect(getSetting("expandedPersonaTools")).toEqual({ "persona-1": true });
    expect(getSetting("personaCardSections")).toBeUndefined();
  });
});

describe("WorkforcePersonaCard — header dot", () => {
  it("shows the persona's aggregate, labelled, without changing the toggle's name", () => {
    const view = personaView([
      makeConversation({ id: "1", activity: "ready" }),
      makeConversation({ id: "2", activity: "busy" }),
      makeConversation({ id: "3", activity: "busy" }),
    ]);
    renderCard([], persona, { view });
    const toggle = screen.getByRole("button", { name: "Collapse persona Finance Assistant" });
    const dot = within(toggle).getByRole("img", { name: "Working — 2 conversations" });
    expect(dot).toHaveAttribute("data-activity", "busy");
    expect(toggle).toHaveAccessibleDescription("Working — 2 conversations");
  });

  it("shows no dot when no conversation has an activity", () => {
    renderCard([], persona, { view: personaView([makeConversation({ id: "1" })]) });
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
