/**
 * Sociable tests for the Audit Logs "Tool Calls" tab (ToolCallsTab).
 *
 * Cluster: ToolCallsTab → useClient (real) → fetch (seam).
 *
 * External seams mocked: fetch, next/navigation.
 *
 * `STATUS_OPTIONS` (the status-filter dropdown's source of
 * truth) is not exercised by any other test in the repo, so deleting the
 * `skill_unavailable` entry left the full frontend suite
 * green. Two behaviours pinned: the option renders in the filter dropdown,
 * and selecting it actually filters the table to `status="skill_unavailable"`
 * rows.
 */

import type { AuditEventResponse } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ToolCallsTab } from "./ToolCallsTab";

// ── Hoist fetch stub ───────────────────────────────────────────────────────────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// The URL query as a tiny external store, so `router.replace` really re-renders the tab.
const urlStore = vi.hoisted(() => {
  let params = new URLSearchParams();
  const listeners = new Set<() => void>();
  return {
    get: () => params,
    set(next: string) {
      params = new URLSearchParams(next);
      for (const l of listeners) l();
    },
    subscribe(l: () => void) {
      listeners.add(l);
      return () => listeners.delete(l);
    },
  };
});
const replaceMock = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useRouter: () => ({
      push: vi.fn(),
      replace: (url: string) => {
        replaceMock(url);
        urlStore.set(url.split("?")[1] ?? "");
      },
    }),
    usePathname: () => "/admin/audit",
    useSearchParams: () => useSyncExternalStore(urlStore.subscribe, urlStore.get, urlStore.get),
  };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeEvent(overrides: Partial<AuditEventResponse>): AuditEventResponse {
  return {
    id: "evt-1",
    timestamp: "2026-09-03T00:00:00Z",
    user_id: "11111111-1111-1111-1111-111111111111",
    user_email: "owner@example.com",
    user_display_name: "Owner",
    user_role: "employee",
    skill_group: "ops",
    skill_name: "send-email",
    supervisor_model_id: null,
    subagent_model_id: null,
    mcp_server: null,
    mcp_tool: null,
    arguments: null,
    response_summary: null,
    latency_ms: null,
    status: "success",
    ...overrides,
  };
}

const SUCCESS_EVENT = makeEvent({
  id: "evt-success",
  skill_name: "success-skill",
  status: "success",
});

const SKILL_UNAVAILABLE_EVENT = makeEvent({
  id: "evt-unavailable",
  skill_name: "unavailable-skill",
  status: "skill_unavailable",
});

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

beforeEach(() => {
  fetchStub.mockReset();
  replaceMock.mockReset();
  urlStore.set("");
  localStorage.clear();
  localStorage.setItem("collhive_token", "test-token");
});

function setupFetch(events: AuditEventResponse[], next_cursor: string | null = null) {
  fetchStub.mockImplementation((input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url.includes("/api/admin/audit/events")) {
      return Promise.resolve(jsonResponse({ items: events, next_cursor }));
    }
    return Promise.resolve(jsonResponse({}, 404));
  });
}

/** The query of every audit-events request made so far. */
function eventQueries(): URLSearchParams[] {
  return fetchStub.mock.calls
    .map((c) => (typeof c[0] === "string" ? c[0] : String(c[0])))
    .filter((u) => u.includes("/api/admin/audit/events"))
    .map((u) => new URL(u).searchParams);
}

function lastQuery(): URLSearchParams {
  const all = eventQueries();
  return all[all.length - 1];
}

function renderTab() {
  return render(
    <Wrapper>
      <ToolCallsTab />
    </Wrapper>
  );
}

describe("ToolCallsTab — skill_unavailable status filter", () => {
  it("renders a 'Skill Unavailable' option in the status filter dropdown", async () => {
    setupFetch([SUCCESS_EVENT, SKILL_UNAVAILABLE_EVENT]);

    renderTab();

    const select = await screen.findByLabelText("Filter by status");
    const option = within(select).getByRole("option", { name: "Skill Unavailable" });
    expect((option as HTMLOptionElement).value).toBe("skill_unavailable");
  });

  it("sends the chosen status to the server instead of filtering in the browser", async () => {
    setupFetch([SUCCESS_EVENT, SKILL_UNAVAILABLE_EVENT]);
    renderTab();
    await screen.findByText("success-skill");

    fireEvent.change(screen.getByLabelText("Filter by status"), {
      target: { value: "skill_unavailable" },
    });

    await waitFor(() => expect(lastQuery().get("status")).toBe("skill_unavailable"));
    expect(replaceMock).toHaveBeenLastCalledWith("/admin/audit?status=skill_unavailable");
  });
});

// ── server-side search ─────────────────────────────────────────

function isoDaysAgo(days: number): string {
  const d = new Date();
  d.setDate(d.getDate() - days);
  const m = String(d.getMonth() + 1).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${String(d.getDate()).padStart(2, "0")}`;
}

describe("ToolCallsTab — server-side search", () => {
  it("loads the picker's default window without q, and names tool and server in the placeholder", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    expect(lastQuery().has("q")).toBe(false);
    // The window the pickers show: local midnight of 30 days ago up to local midnight after today.
    const start = new Date();
    start.setHours(0, 0, 0, 0);
    start.setDate(start.getDate() - 30);
    const end = new Date();
    end.setHours(0, 0, 0, 0);
    end.setDate(end.getDate() + 1);
    expect(new Date(lastQuery().get("from") as string).getTime()).toBe(start.getTime());
    expect(new Date(lastQuery().get("to") as string).getTime()).toBe(end.getTime());
    expect(screen.getByPlaceholderText("Search by user, skill, tool or server…")).toBeVisible();
  });

  it("sends q debounced and writes it to the URL", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    const before = eventQueries().length;

    fireEvent.change(screen.getByLabelText("Search audit events"), {
      target: { value: "create_order" },
    });
    // Not yet: the debounce holds the request back.
    expect(replaceMock).not.toHaveBeenCalled();
    expect(eventQueries().length).toBe(before);

    await waitFor(() => expect(lastQuery().get("q")).toBe("create_order"), { timeout: 3000 });
    expect(replaceMock).toHaveBeenLastCalledWith("/admin/audit?q=create_order");
    // One request for the whole burst of typing.
    expect(eventQueries().length).toBe(before + 1);
  });

  it("reproduces the view from the URL: filters in the controls and in the request", async () => {
    const from = isoDaysAgo(10);
    const to = isoDaysAgo(2);
    urlStore.set(`q=invoice&status=error&from=${from}&to=${to}`);
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");

    const q = lastQuery();
    expect(q.get("q")).toBe("invoice");
    expect(q.get("status")).toBe("error");
    expect(new Date(q.get("from") as string).getTime()).toBe(
      new Date(`${from}T00:00:00`).getTime()
    );
    const dayAfter = new Date(`${to}T00:00:00`);
    dayAfter.setDate(dayAfter.getDate() + 1);
    expect(new Date(q.get("to") as string).getTime()).toBe(dayAfter.getTime());
    expect((screen.getByLabelText("Search audit events") as HTMLInputElement).value).toBe(
      "invoice"
    );
    expect((screen.getByLabelText("Filter by status") as HTMLSelectElement).value).toBe("error");
    expect((screen.getByLabelText("From date") as HTMLInputElement).value).toBe(from);
    expect((screen.getByLabelText("To date") as HTMLInputElement).value).toBe(to);
  });

  it("the date pickers default to the last 30 days", async () => {
    setupFetch([]);
    renderTab();
    await screen.findByText("No events found.");
    expect((screen.getByLabelText("From date") as HTMLInputElement).value).toBe(isoDaysAgo(30));
    expect((screen.getByLabelText("To date") as HTMLInputElement).value).toBe(isoDaysAgo(0));
  });

  it("changing the range writes it to the URL and sends it", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    const from = isoDaysAgo(50);
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: from } });
    await waitFor(() => expect(lastQuery().has("from")).toBe(true));
    expect(replaceMock).toHaveBeenLastCalledWith(`/admin/audit?from=${from}`);
  });

  it("refuses a range over 90 days before sending, with a message naming the limit", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    const before = eventQueries().length;

    fireEvent.change(screen.getByLabelText("From date"), { target: { value: isoDaysAgo(120) } });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("limited to 90 days");
    expect(eventQueries().length).toBe(before);
  });

  it("accepts a range of exactly 90 days", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: isoDaysAgo(89) } });
    await waitFor(() => expect(lastQuery().has("from")).toBe(true));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("Load more appends the next page with the cursor, and disappears on the last page", async () => {
    let call = 0;
    fetchStub.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (!url.includes("/api/admin/audit/events")) return Promise.resolve(jsonResponse({}, 404));
      call += 1;
      return Promise.resolve(
        jsonResponse(
          call === 1
            ? { items: [SUCCESS_EVENT], next_cursor: "cursor-2" }
            : { items: [SKILL_UNAVAILABLE_EVENT], next_cursor: null }
        )
      );
    });
    renderTab();
    await screen.findByText("success-skill");

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));

    await screen.findByText("unavailable-skill");
    expect(screen.getByText("success-skill")).toBeInTheDocument();
    expect(lastQuery().get("cursor")).toBe("cursor-2");
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("shows a load error, and the server's message on a 422", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(jsonResponse({ detail: "The date range is limited to 90 days" }, 422))
    );
    renderTab();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The date range is limited to 90 days");
  });

  it("shows a generic load error on a server failure", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse({}, 500)));
    renderTab();
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not load/i);
  });

  it("shows the empty state", async () => {
    setupFetch([]);
    renderTab();
    expect(await screen.findByText("No events found.")).toBeInTheDocument();
  });
});

// ── edge cases ─────────────────────────────────────────────────────

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

const pageResponse = (items: AuditEventResponse[], next_cursor: string | null = null) =>
  jsonResponse({ items, next_cursor });

describe("ToolCallsTab — edge cases", () => {
  it("caps the search box at 200 characters and clamps a longer q from the URL", async () => {
    urlStore.set(`q=${"a".repeat(201)}`);
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    const input = screen.getByLabelText("Search audit events") as HTMLInputElement;
    expect(input.maxLength).toBe(200);
    expect(input.value).toHaveLength(200);
    expect(lastQuery().get("q")).toHaveLength(200);
  });

  it("shows a generic message, and does not crash, when a 422 carries a list detail", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          { detail: [{ type: "string_too_long", loc: ["query", "q"], msg: "too long" }] },
          422
        )
      )
    );
    renderTab();
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not load/i);
  });

  it("holds the search back for 300 ms", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    vi.useFakeTimers();
    try {
      fireEvent.change(screen.getByLabelText("Search audit events"), {
        target: { value: "invoice" },
      });
      act(() => {
        vi.advanceTimersByTime(299);
      });
      expect(replaceMock).not.toHaveBeenCalled();
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(replaceMock).toHaveBeenCalledWith("/admin/audit?q=invoice");
    } finally {
      vi.useRealTimers();
    }
  });

  it("follows the URL when it changes under it (Back, a link)", async () => {
    urlStore.set("q=foo");
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    expect((screen.getByLabelText("Search audit events") as HTMLInputElement).value).toBe("foo");

    act(() => urlStore.set("q=barbaz&status=error"));

    await waitFor(() =>
      expect((screen.getByLabelText("Search audit events") as HTMLInputElement).value).toBe(
        "barbaz"
      )
    );
    await waitFor(() => expect(lastQuery().get("q")).toBe("barbaz"));
    expect((screen.getByLabelText("Filter by status") as HTMLSelectElement).value).toBe("error");
  });

  it("aborts a superseded first-page request and ignores its late answer", async () => {
    const first = deferred<Response>();
    const signals: AbortSignal[] = [];
    let call = 0;
    fetchStub.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (!String(input).includes("/api/admin/audit/events")) {
        return Promise.resolve(jsonResponse({}, 404));
      }
      call += 1;
      if (init?.signal) signals.push(init.signal);
      return call === 1 ? first.promise : Promise.resolve(pageResponse([SKILL_UNAVAILABLE_EVENT]));
    });
    renderTab();
    await waitFor(() => expect(call).toBe(1));

    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "error" } });
    await screen.findByText("unavailable-skill");
    expect(signals[0].aborted).toBe(true);

    await act(async () => {
      first.resolve(pageResponse([SUCCESS_EVENT]));
    });
    expect(screen.queryByText("success-skill")).not.toBeInTheDocument();
    expect(screen.getByText("unavailable-skill")).toBeInTheDocument();
  });

  it("hides Load more while a new first page loads, and drops a late old-cursor page", async () => {
    const more = deferred<Response>();
    const signals: AbortSignal[] = [];
    let call = 0;
    fetchStub.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (!String(input).includes("/api/admin/audit/events")) {
        return Promise.resolve(jsonResponse({}, 404));
      }
      call += 1;
      if (init?.signal) signals.push(init.signal);
      if (call === 1) return Promise.resolve(pageResponse([SUCCESS_EVENT], "old-cursor"));
      if (call === 2) return more.promise;
      return new Promise(() => {}); // the new first page stays pending
    });
    renderTab();
    await screen.findByText("success-skill");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(call).toBe(2));

    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "error" } });
    await waitFor(() => expect(call).toBe(3));
    // The in-flight Load more request is aborted, not just ignored.
    expect(signals[1].aborted).toBe(true);
    expect(screen.queryByRole("button", { name: /Load more|Loading/ })).not.toBeInTheDocument();

    await act(async () => {
      more.resolve(pageResponse([SKILL_UNAVAILABLE_EVENT], "next"));
    });
    expect(screen.queryByText("unavailable-skill")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Load more|Loading/ })).not.toBeInTheDocument();
  });

  it("clears the rows and Load more under the 90-day refusal, and marks the date fields", async () => {
    setupFetch([SUCCESS_EVENT], "cursor-2");
    renderTab();
    await screen.findByText("success-skill");
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("From date"), { target: { value: isoDaysAgo(120) } });

    const alert = await screen.findByRole("alert");
    expect(screen.queryByText("success-skill")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    for (const label of ["From date", "To date"]) {
      const input = screen.getByLabelText(label);
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(input).toHaveAttribute("aria-describedby", alert.id);
    }
  });

  it("does not search under 3 characters: a hint, no rows, no request", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    await screen.findByText("success-skill");
    const before = eventQueries().length;

    act(() => urlStore.set("q=ab"));

    expect(await screen.findByText(/at least 3 characters/i)).toBeInTheDocument();
    expect(screen.queryByText("success-skill")).not.toBeInTheDocument();
    expect(eventQueries().length).toBe(before);
  });

  it("shows the date as well as the time on each row", async () => {
    setupFetch([makeEvent({ id: "evt-when", skill_name: "when-skill" })]);
    renderTab();
    const row = (await screen.findByText("when-skill")).closest("tr") as HTMLElement;
    expect(within(row).getByText("Sep 3")).toBeInTheDocument();
  });
});

// ── DataTable + InlinePanel expand ─────────────────────────

describe("ToolCallsTab — expandable row on DataTable", () => {
  it("clicking a row's cell expands an InlinePanel, with the raw object kept under Raw", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();

    const cell = await screen.findByText("success-skill");
    fireEvent.click(cell);

    expect(await screen.findByText("Event Details")).toBeInTheDocument();
    expect(screen.getByText(/"id": "evt-success"/)).toBeInTheDocument();
  });

  it("the panel's Close button collapses it again", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();

    fireEvent.click(await screen.findByText("success-skill"));
    await screen.findByText("Event Details");

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByText("Event Details")).not.toBeInTheDocument());
  });
});

// ── a failed turn's row, and the curated Event Details panel ──

const FAILED_EVENT = makeEvent({
  id: "evt-failed",
  skill_group: "Finance Ops",
  skill_name: null,
  mcp_server: "Inventory",
  mcp_tool: "list_items",
  arguments: { account: "main" },
  status: "error",
  response_summary: "The integration encountered an error and could not complete your request.",
  latency_ms: 2253,
  conversation_id: "22222222-2222-2222-2222-222222222222",
  error_code: "tool_error",
  error_phase: "tool",
  error_type: "McpCallError",
  subagent_model_name: "Answer Sonnet",
  token_usage: { input_tokens: 1200, output_tokens: 30, requests: 2 },
  usage_cost: { cost_usd: "0.00120000", partial: true },
});

describe("ToolCallsTab — a failed turn's row", () => {
  it("shows the persona, the error code in red and the failed tool's server", async () => {
    setupFetch([FAILED_EVENT]);
    renderTab();
    const row = (await screen.findByText("Finance Ops")).closest("tr") as HTMLElement;
    const code = within(row).getByText("tool_error");
    expect(code).toHaveStyle({ color: "var(--color-error)" });
    expect(within(row).getByText("list_items")).toBeInTheDocument();
    expect(within(row).getByText("Inventory")).toBeInTheDocument();
  });

  it("prefers the skill to the persona, and shows a dash only when the row has neither", async () => {
    setupFetch([
      makeEvent({ id: "a", skill_name: "send-email", skill_group: "Mail" }),
      makeEvent({ id: "b", skill_name: null, skill_group: null, mcp_server: null }),
    ]);
    renderTab();
    const withSkill = (await screen.findByText("send-email")).closest("tr") as HTMLElement;
    expect(within(withSkill).queryByText("Mail")).not.toBeInTheDocument();
    const rows = screen.getAllByRole("row");
    const bare = rows.find(
      (r) => r !== withSkill && within(r).queryAllByText("—").length > 0
    ) as HTMLElement;
    expect(bare).toBeDefined();
  });

  it("opens a labelled panel: sections, no nulls, the cost and the models", async () => {
    setupFetch([FAILED_EVENT]);
    renderTab();
    fireEvent.click(await screen.findByText("Finance Ops"));

    const panel = (await screen.findByText("Event Details")).closest("section") as HTMLElement;
    for (const heading of ["What", "Outcome", "Models and cost", "Links"]) {
      expect(within(panel).getByRole("heading", { name: heading })).toBeInTheDocument();
    }
    expect(within(panel).getByText("Failed during")).toBeInTheDocument();
    expect(within(panel).getByText("Tool call")).toBeInTheDocument();
    expect(within(panel).getByText("McpCallError")).toBeInTheDocument();
    expect(within(panel).getByText("Answer Sonnet")).toBeInTheDocument();
    expect(within(panel).getByText("1,200 in / 30 out")).toBeInTheDocument();
    expect(within(panel).getByText("≈ $0.001 (partial)")).toBeInTheDocument();
    // Null fields are not rendered as lines.
    expect(within(panel).queryByText("Skill")).not.toBeInTheDocument();
    expect(within(panel).queryByText("Routing model")).not.toBeInTheDocument();
    expect(within(panel).queryByText("null")).not.toBeInTheDocument();
  });

  it("an old row (no failure columns, no models) shows only what it has", async () => {
    setupFetch([SUCCESS_EVENT]);
    renderTab();
    fireEvent.click(await screen.findByText("success-skill"));
    const panel = (await screen.findByText("Event Details")).closest("section") as HTMLElement;
    expect(within(panel).queryByRole("heading", { name: "Models and cost" })).toBeNull();
    expect(within(panel).queryByText("Error code")).not.toBeInTheDocument();
  });

  it("loads the turn's trace only when asked", async () => {
    fetchStub.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/trace")) {
        return Promise.resolve(
          jsonResponse([
            {
              id: "t1",
              audit_event_id: "evt-failed",
              sequence: 3,
              event_type: "turn_error",
              actor: "chat",
              payload: { code: "tool_error" },
              timestamp: "2026-09-03T00:00:01Z",
            },
          ])
        );
      }
      return Promise.resolve(jsonResponse({ items: [FAILED_EVENT], next_cursor: null }));
    });
    renderTab();
    fireEvent.click(await screen.findByText("Finance Ops"));
    await screen.findByText("Event Details");
    expect(fetchStub.mock.calls.some((c) => String(c[0]).includes("/trace"))).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Show trace" }));
    expect(await screen.findByText(/3\. turn_error/)).toBeInTheDocument();
  });

  it("marks an Answer check's row with a pill and leaves a turn's row plain", async () => {
    setupFetch([
      makeEvent({
        id: "evt-check",
        skill_name: null,
        skill_group: "Research",
        answer_check_message_id: "22222222-2222-2222-2222-222222222222",
      }),
      makeEvent({ id: "evt-turn", skill_name: "plain-skill" }),
    ]);
    render(<ToolCallsTab />, { wrapper: Wrapper });
    await screen.findByText("plain-skill");
    expect(screen.getAllByText("Answer check")).toHaveLength(1);
    const row = screen.getByText("Research").closest("tr");
    expect(within(row as HTMLElement).getByText("Answer check")).toBeTruthy();
  });

  it("marks a prompt improvement's row with its own pill", async () => {
    setupFetch([
      makeEvent({
        id: "evt-improve",
        skill_name: null,
        skill_group: null,
        prompt_improvement: true,
      }),
      makeEvent({ id: "evt-turn", skill_name: "plain-skill" }),
    ]);
    render(<ToolCallsTab />, { wrapper: Wrapper });
    await screen.findByText("plain-skill");
    expect(screen.getAllByText("Prompt improvement")).toHaveLength(1);
    expect(screen.queryByText("Answer check")).toBeNull();
  });
});
