/**
 * Sociable tests for the admin Activity page.
 *
 * Cluster: ActivityPageInner -> usePolledRead / DataTable / CollapsibleSection
 * -> useClient (real) -> fetch (seam). External seams mocked: fetch,
 * next/navigation, time (vitest fake timers).
 */
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ActivityPageInner } from "./ActivityPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/activity",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const URL = "http://localhost:8000/api/admin/platform/activity";
const CONV = "11111111-2222-3333-4444-555555555555";

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function turn(over: Record<string, unknown> = {}) {
  return {
    user_id: "u1",
    user_display_name: "Ada Lovelace",
    user_email: "ada@example.com",
    conversation_id: CONV,
    conversation_short: "11111111",
    persona_names: ["Finance", "Legal"],
    state: "running",
    wait_reason: null,
    queued_at: null,
    started_at: "2026-10-26T10:00:00Z",
    runner_label: "host-a:42",
    live: true,
    heartbeat_seconds: 1,
    current_step: {
      kind: "tool",
      name: "search",
      provider_name: null,
      server_display_name: "Docs",
      seconds: 40,
    },
    connections_held: 2,
    ...over,
  };
}

function activity(over: Record<string, unknown> = {}) {
  return {
    generated_at: "2026-10-26T10:00:05Z",
    database: {
      max_connections: 100,
      total: 3,
      by_state: {
        active: 1,
        idle: 2,
        idle_in_transaction: 0,
        idle_in_transaction_aborted: 0,
        other: 0,
      },
    },
    connections: [
      {
        pid: 4711,
        application_name: "collhive-a",
        state: "active",
        state_seconds: 3,
        wait_event_type: "Client",
        wait_event: "ClientRead",
        process_id: "p1",
        listen: false,
        holder: {
          kind: "turn",
          user_id: "u1",
          conversation_id: CONV,
          turn_id: "t1",
          run_id: null,
          label: "turn",
          held_seconds: 3,
        },
      },
      {
        pid: 4712,
        application_name: "collhive-a:listen",
        state: "idle",
        state_seconds: 90,
        wait_event_type: null,
        wait_event: null,
        process_id: "p1",
        listen: true,
        holder: null,
      },
    ],
    processes: [
      {
        id: "p1",
        role: "all",
        label: "host-a:42",
        application_name: "collhive-a",
        started_at: "2026-10-26T09:00:00Z",
        updated_at: "2026-10-26T10:00:00Z",
        pool: { size: 18, checked_out: 3, overflow: 0, max_overflow: 10 },
        listen_connected: true,
        chat_slots: { in_use: 1, cap: 32 },
        model_calls: [
          {
            kind: "model",
            name: "Claude Opus",
            provider_name: "Anthropic",
            server_display_name: null,
            holder_kind: "turn",
            holder_label: "chat turn",
            seconds: 12,
          },
        ],
        tool_calls: [],
        connections_matched: 2,
      },
    ],
    turns: [turn()],
    turns_truncated: false,
    other_holders: [
      {
        kind: "automation_run",
        label: "Nightly report",
        run_id: "r1",
        connections: 1,
        model_calls: 2,
        tool_calls: 3,
      },
    ],
    totals: {
      connections_in_use: 3,
      max_connections: 100,
      turns_running: 1,
      turns_queued: 4,
      turns_paused: 2,
      oldest_queue_wait_seconds: 184,
      model_calls: 5,
      tool_calls: 6,
    },
    attribution: { available: true, reason: null },
    ...over,
  };
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ActivityPageInner />
    </AuthProvider>
  );
}

function reads(): number {
  return fetchStub.mock.calls.filter(([u]) => u === URL).length;
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(Date.parse("2026-10-26T10:00:05Z"));
  fetchStub.mockReset();
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ActivityPageInner", () => {
  it("renders the totals, turns, processes, connections and other holders", async () => {
    fetchStub.mockResolvedValue(json(activity()));
    renderPage();

    expect(await screen.findByTestId("total-connections")).toHaveTextContent("3 / 100");
    expect(screen.getByTestId("total-running")).toHaveTextContent("1");
    expect(screen.getByTestId("total-queued")).toHaveTextContent("4");
    expect(screen.getByTestId("total-paused")).toHaveTextContent("2");
    expect(screen.getByTestId("total-model-calls")).toHaveTextContent("5");
    expect(screen.getByTestId("total-tool-calls")).toHaveTextContent("6");
    expect(screen.getByTestId("total-oldest-wait")).toHaveTextContent("3 min");

    const turns = screen.getByRole("table", { name: "Chat turns" });
    const row = within(turns).getAllByRole("row")[1];
    expect(row).toHaveTextContent("Ada Lovelace");
    expect(row).toHaveTextContent("ada@example.com");
    expect(row).toHaveTextContent("Finance, Legal");
    expect(row).toHaveTextContent("11111111");
    expect(row).toHaveTextContent("Running");
    expect(row).toHaveTextContent("tool: search on Docs · 40 s");
    expect(row).toHaveTextContent("host-a:42");
    expect(row).not.toHaveTextContent("no heartbeat");
    expect(within(turns).queryByRole("button")).not.toBeInTheDocument();

    const proc = screen.getByTestId("activity-process");
    expect(proc).toHaveTextContent("all");
    expect(proc).toHaveTextContent("3 / 18 · overflow 0 / 10");
    expect(proc).toHaveTextContent("1 / 32");
    expect(proc).toHaveTextContent("model: Claude Opus · 12 s · turn");
    expect(proc).not.toHaveTextContent("turn chat turn");

    expect(screen.getByTestId("other-holder")).toHaveTextContent(
      "automation_run · Nightly report — 1 connections · 2 model calls · 3 tool calls"
    );
    expect(screen.queryByTestId("attribution-notice")).not.toBeInTheDocument();
  });

  it("keeps the connections collapsed with the count and states in the header, and opens them", async () => {
    fetchStub.mockResolvedValue(json(activity()));
    renderPage();
    await screen.findByTestId("total-connections");

    const section = screen.getByTestId("activity-connections");
    expect(section).toHaveTextContent("Connections (2)");
    expect(screen.getByTestId("connections-by-state")).toHaveTextContent("1 active · 2 idle");
    expect(screen.queryByRole("table", { name: "Database connections" })).not.toBeInTheDocument();

    await userEvent.click(within(section).getByRole("button", { name: "Expand section" }));
    const table = screen.getByRole("table", { name: "Database connections" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("4711");
    expect(rows[0]).toHaveTextContent("host-a:42");
    expect(rows[0]).toHaveTextContent("Client:ClientRead");
    // A turn's connection reads as its user and short conversation id.
    expect(rows[0]).toHaveTextContent("turn · Ada Lovelace · 11111111");
    expect(rows[1]).toHaveTextContent("LISTEN");
  });

  it("says why connections cannot be matched, and shows — for connections held", async () => {
    fetchStub.mockResolvedValue(
      json(
        activity({
          attribution: { available: false, reason: "no_application_names" },
          turns: [turn({ connections_held: null })],
        })
      )
    );
    renderPage();
    const notice = await screen.findByTestId("attribution-notice");
    expect(notice).toHaveTextContent("Connections can't be matched to processes");
    expect(notice).toHaveTextContent("connection pooler");
    expect(notice).not.toHaveAttribute("role", "alert");
    const row = within(screen.getByRole("table", { name: "Chat turns" })).getAllByRole("row")[1];
    expect(row.querySelectorAll("td")[5]).toHaveTextContent("—");
  });

  it("words the other attribution reason too", async () => {
    fetchStub.mockResolvedValue(
      json(activity({ attribution: { available: false, reason: "backend_pids_unmatched" } }))
    );
    renderPage();
    expect(await screen.findByTestId("attribution-notice")).toHaveTextContent(
      "does not report which process owns each connection"
    );
  });

  it("shows a turn that is queued with its reason, and one that stopped beating", async () => {
    fetchStub.mockResolvedValue(
      json(
        activity({
          turns: [
            turn({
              state: "queued",
              wait_reason: "capacity",
              current_step: null,
              runner_label: null,
            }),
            turn({
              conversation_id: "y",
              conversation_short: "cafef00d",
              state: "paused",
              wait_reason: "tool_limit",
              current_step: null,
            }),
            turn({
              conversation_id: "x",
              conversation_short: "deadbeef",
              live: false,
              heartbeat_seconds: 45,
            }),
          ],
        })
      )
    );
    renderPage();
    await screen.findByTestId("total-connections");
    const rows = within(screen.getByRole("table", { name: "Chat turns" })).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("Queued · every chat slot is busy");
    expect(rows[1].querySelectorAll("td")[4]).toHaveTextContent("—");
    expect(rows[2]).toHaveTextContent("Paused · waiting for the user's answer (tool-call limit)");
    expect(rows[3]).toHaveTextContent("no heartbeat for 45 s");
  });

  it("words the other wait reasons for an admin and falls back to the raw value", async () => {
    fetchStub.mockResolvedValue(
      json(
        activity({
          turns: [
            turn({ state: "queued", wait_reason: "user_limit", conversation_id: "a" }),
            turn({ state: "queued", wait_reason: "no_runner", conversation_id: "b" }),
            turn({ state: "paused", wait_reason: "desktop", conversation_id: "c" }),
            turn({ state: "queued", wait_reason: "something_new", conversation_id: "d" }),
          ],
        })
      )
    );
    renderPage();
    await screen.findByTestId("total-connections");
    const rows = within(screen.getByRole("table", { name: "Chat turns" })).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("the user's running-turns limit");
    expect(rows[2]).toHaveTextContent("no chat runner is running");
    expect(rows[3]).toHaveTextContent("waiting for the user's desktop app");
    expect(rows[4]).toHaveTextContent("Queued · something_new");
  });

  it("shows — for a process without a pool, chat slots or LISTEN state", async () => {
    const base = activity();
    fetchStub.mockResolvedValue(
      json({
        ...base,
        processes: [{ ...base.processes[0], pool: null, chat_slots: null, listen_connected: null }],
      })
    );
    renderPage();
    const proc = await screen.findByTestId("activity-process");
    for (const label of ["Pool", "LISTEN connected", "Chat slots"]) {
      const field = within(proc).getByText(label).parentElement as HTMLElement;
      expect(field).toHaveTextContent(`${label}—`);
    }
  });

  it("shows — for a connection with no process, and names only the user for a holder with no conversation", async () => {
    const base = activity();
    const holder = base.connections[0].holder as Record<string, unknown>;
    fetchStub.mockResolvedValue(
      json({
        ...base,
        turns: [
          turn({ conversation_id: "c1", conversation_short: "aaaaaaaa" }),
          turn({ conversation_id: "c2", conversation_short: "bbbbbbbb" }),
        ],
        connections: [
          {
            ...base.connections[0],
            process_id: null,
            holder: { ...holder, conversation_id: null },
          },
        ],
      })
    );
    renderPage();
    await screen.findByTestId("total-connections");
    const section = screen.getByTestId("activity-connections");
    await userEvent.click(within(section).getByRole("button", { name: "Expand section" }));
    const row = within(screen.getByRole("table", { name: "Database connections" })).getAllByRole(
      "row"
    )[1];
    expect(row.querySelectorAll("td")[1]).toHaveTextContent("—");
    expect(row).toHaveTextContent("turn · Ada Lovelace");
    expect(row).not.toHaveTextContent("aaaaaaaa");
    expect(row).not.toHaveTextContent("bbbbbbbb");
  });

  it("stops refetching while the tab is hidden and resumes when it is visible again", async () => {
    let hidden = true;
    Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
    try {
      fetchStub.mockImplementation(() => Promise.resolve(json(activity())));
      renderPage();
      await screen.findByTestId("total-connections");
      expect(reads()).toBe(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(35_000);
      });
      expect(reads()).toBe(1);

      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(reads()).toBe(2);
    } finally {
      Reflect.deleteProperty(document, "hidden");
    }
  });

  it("notes when the turn list is truncated", async () => {
    fetchStub.mockResolvedValue(json(activity({ turns_truncated: true })));
    renderPage();
    expect(await screen.findByTestId("turns-truncated")).toHaveTextContent("Showing the first 1");
  });

  it("does not say truncated otherwise", async () => {
    fetchStub.mockResolvedValue(json(activity()));
    renderPage();
    await screen.findByTestId("total-connections");
    expect(screen.queryByTestId("turns-truncated")).not.toBeInTheDocument();
  });

  it("shows the empty state when no turn runs", async () => {
    fetchStub.mockResolvedValue(json(activity({ turns: [], other_holders: [], processes: [] })));
    renderPage();
    expect(await screen.findByText("No chat turns are running or queued.")).toBeInTheDocument();
    expect(screen.queryByTestId("activity-other-holders")).not.toBeInTheDocument();
  });

  it("shows an error when the first read fails", async () => {
    fetchStub.mockResolvedValue(json({ detail: "boom" }, 500));
    renderPage();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByTestId("activity-totals")).not.toBeInTheDocument();
  });

  it("keeps the last data and shows the error when a later read fails", async () => {
    fetchStub.mockResolvedValueOnce(json(activity()));
    fetchStub.mockResolvedValue(json({ detail: "boom" }, 500));
    renderPage();
    await screen.findByTestId("total-connections");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByTestId("total-connections")).toHaveTextContent("3 / 100");
  });

  it("refetches on the polling interval and counts the age since the last read", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(json(activity())));
    renderPage();
    await screen.findByTestId("total-connections");
    expect(reads()).toBe(1);
    expect(screen.getByTestId("activity-updated")).toHaveTextContent("Updated just now");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(screen.getByTestId("activity-updated")).toHaveTextContent("Updated 5 s ago");
    expect(reads()).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(reads()).toBe(2);
    expect(screen.getByTestId("activity-updated")).toHaveTextContent("Updated just now");
  });
});
