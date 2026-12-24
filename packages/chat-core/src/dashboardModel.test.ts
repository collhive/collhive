import type {
  ConversationSummary,
  DashboardConversation,
  DashboardOut,
  DashboardRun,
  EmployeePersona,
  EmployeePersonaAutomation,
} from "@collhive/types";
import { describe, expect, it } from "vitest";
import { confirmToPrompt, DASHBOARD_SECTION_LIMIT, deriveDashboard } from "./dashboardModel";

const NOW = new Date("2026-12-24T12:00:00Z");

function conv(
  id: string,
  over: Partial<ConversationSummary> = {},
  pause: DashboardConversation["pause"] = null
): DashboardConversation {
  return {
    conversation: {
      id,
      created_at: "2026-12-20T00:00:00Z",
      last_message_at: "2026-12-24T10:00:00Z",
      message_count: 2,
      title: `Chat ${id}`,
      personas: [{ id: "p1", name: "Ana" }],
      ...over,
    } as ConversationSummary,
    pause,
  };
}

function run(id: string, over: Partial<DashboardRun> = {}): DashboardRun {
  return {
    run_id: id,
    automation_id: `a-${id}`,
    display_name: `Run ${id}`,
    persona_id: "p1",
    status: "success",
    trigger: "scheduled",
    started_at: "2026-12-24T09:00:00Z",
    ...over,
  };
}

function auto(id: string, over: Partial<EmployeePersonaAutomation> = {}) {
  return {
    id: `i-${id}`,
    blueprint_id: id,
    display_name: `Auto ${id}`,
    enabled: true,
    status: "active",
    needs_tool_approval: false,
    next_run_at: null,
    ...over,
  } as EmployeePersonaAutomation;
}

function persona(id: string, automations: EmployeePersonaAutomation[]): EmployeePersona {
  return { id, name: id, automations } as EmployeePersona;
}

describe("deriveDashboard", () => {
  it("is empty for no data", () => {
    const m = deriveDashboard(null, [], NOW);
    expect(m.needsCount).toBe(0);
    expect(m.needsYou.total + m.running.total + m.ready.total + m.comingUp.total).toBe(0);
  });

  it("sorts conversations into the sections by their dot, newest first", () => {
    const data: DashboardOut = {
      conversations: [
        conv("old-fail", { activity: "failed", last_message_at: "2026-12-23T00:00:00Z" }),
        conv(
          "pause",
          { activity: "needs_input", last_message_at: "2026-12-24T11:00:00Z" },
          {
            reason: "user_choice",
          }
        ),
        conv("busy", { activity: "busy" }),
        conv("done", { activity: "ready" }),
        conv("plain"),
      ],
      running_runs: [run("r1", { status: "running" })],
      recent_runs: [],
    };
    const m = deriveDashboard(data, [], NOW);
    expect(m.needsYou.items.map((i) => [i.conversationId, i.kind])).toEqual([
      ["pause", "question"],
      ["old-fail", "failed"],
    ]);
    expect(m.running.items.map((i) => i.kind).sort()).toEqual(["chat_running", "run_running"]);
    expect(m.ready.items.map((i) => i.conversationId)).toEqual(["done"]);
    expect(m.needsCount).toBe(2);
    expect(m.recentConversations).toHaveLength(5);
  });

  it("carries a paused tool confirm as the conversation's own card prompt", () => {
    const confirm = {
      request_id: "req1",
      tool: "Send email",
      server: "Mail",
      arguments: [{ name: "to", value: "a@b.c", truncated: true }],
      more_arguments: 2,
      dont_ask_again_offered: true,
      destructive: false,
    };
    const m = deriveDashboard(
      {
        conversations: [
          conv("c", { activity: "needs_input" }, { reason: "tool_confirm", confirm }),
        ],
      },
      [],
      NOW
    );
    const item = m.needsYou.items[0];
    expect(item.kind).toBe("confirm");
    expect(item.confirm).toEqual(confirmToPrompt(confirm));
    expect(item.confirm).toMatchObject({
      requestId: "req1",
      tool: "Send email",
      moreArguments: 2,
      dontAskAgainOffered: true,
    });
  });

  it("a tool-confirm pause without its card, and any other pause, opens the page", () => {
    const m = deriveDashboard(
      {
        conversations: [
          conv("a", { activity: "needs_input" }, { reason: "tool_confirm", confirm: null }),
          conv("b", { activity: "needs_input" }, { reason: "tool_limit" }),
          conv("c", { activity: "needs_input" }, null),
        ],
      },
      [],
      NOW
    );
    expect(m.needsYou.items.map((i) => i.kind).sort()).toEqual(["paused", "paused", "tool_limit"]);
  });

  it("reads automations from the personas: needs-you states and the next 7 days", () => {
    const personas = [
      persona("p1", [
        auto("approve", { needs_tool_approval: true }),
        auto("err", { status: "error" }),
        auto("reconsent", { status: "paused_reconsent" }),
        auto("soon", { next_run_at: "2026-12-25T08:00:00Z" }),
        auto("sooner", { next_run_at: "2026-12-24T13:00:00Z" }),
        auto("far", { next_run_at: "2027-01-10T08:00:00Z" }),
        auto("overdue", { next_run_at: "2026-12-24T11:00:00Z" }),
        auto("off", { enabled: false, next_run_at: "2026-12-25T08:00:00Z" }),
      ]),
      persona("p2", [auto("soon", { next_run_at: "2026-12-25T08:00:00Z" })]),
    ];
    const m = deriveDashboard(null, personas, NOW);
    expect(m.needsYou.items.map((i) => i.kind).sort()).toEqual([
      "automation_approval",
      "automation_error",
      "automation_reconsent",
    ]);
    expect(m.comingUp.items.map((i) => i.automationId)).toEqual(["sooner", "soon"]);
    expect(m.needsCount).toBe(3);
  });

  it("keeps every item for 'Show all' and counts the total", () => {
    const conversations = Array.from({ length: 8 }, (_, i) =>
      conv(`c${i}`, { activity: "ready", last_message_at: `2026-12-24T0${i}:00:00Z` })
    );
    const m = deriveDashboard({ conversations }, [], NOW);
    expect(m.ready.total).toBe(8);
    expect(m.ready.items).toHaveLength(8);
    expect(DASHBOARD_SECTION_LIMIT).toBe(5);
  });

  it("leaves automation run logs out of Recently and caps runs at five", () => {
    const m = deriveDashboard(
      {
        conversations: [conv("log", { is_monitoring: true }), conv("real")],
        recent_runs: Array.from({ length: 7 }, (_, i) => run(`r${i}`)),
      },
      [],
      NOW
    );
    expect(m.recentConversations.map((i) => i.conversationId)).toEqual(["real"]);
    expect(m.recentRuns).toHaveLength(5);
  });
});
