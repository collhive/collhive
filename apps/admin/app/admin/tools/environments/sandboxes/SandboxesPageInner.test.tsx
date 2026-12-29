/**
 * Sociable tests for the admin Running sandboxes page.
 *
 * Cluster: SandboxesPageInner → useSandboxPolling / DataTable /
 * StopSandboxModal (ConfirmModal) → useClient (real) → fetch (seam). External
 * seams mocked: fetch, next/navigation, time (vitest fake timers).
 *
 * Behaviour verified:
 *   1. The rows: environment, user, "Used by" (kind only), status, times, and
 *      "Ends" = the earlier of the idle and lifetime expiry; no content.
 *   2. The empty state.
 *   3. Auto-refresh every 10 s, ONE read at a time (a slow read is never
 *      overlapped), backing off on errors and keeping the last rows, stopping
 *      for good on a 404.
 *   4. Stop: a plain confirm (no typed input) with its fixed copy; Cancel
 *      calls nothing; Confirm posts the stop and refreshes; a failure stays
 *      inline; a stop during a read queues exactly one more read.
 */
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SandboxesPageInner } from "./SandboxesPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const pushMock = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock }),
  usePathname: () => "/admin/tools/environments/sandboxes",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const NOW = Date.parse("2026-10-18T12:00:00Z");

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function minutesFromNow(m: number): string {
  return new Date(NOW + m * 60_000).toISOString();
}

function session(over: Record<string, unknown> = {}) {
  return {
    id: "s1",
    environment: { id: "env-1", display_name: "Python sandbox" },
    user: { id: "u1", email: "ada@example.com", display_name: "Ada Lovelace" },
    owner_kind: "conversation",
    owner_id: "c1",
    status: "running",
    started_at: minutesFromNow(-30),
    last_used_at: minutesFromNow(-3),
    idle_timeout_seconds: 900,
    max_lifetime_seconds: 7200,
    idle_expires_at: minutesFromNow(12),
    lifetime_expires_at: minutesFromNow(90),
    ...over,
  };
}

const LIST_URL = "http://localhost:8000/api/admin/tools/environments/sessions";
const ENDED_URL = `${LIST_URL}/ended`;
const CONTAINERS_URL = "http://localhost:8000/api/admin/tools/services/containers";

function endedRow(over: Record<string, unknown> = {}) {
  return {
    id: "e1",
    environment: { id: "env-1", display_name: "Python sandbox" },
    user: { id: "u3", email: "cy@example.com", display_name: "Cy Young" },
    owner_kind: "automation_run",
    owner_id: "r1",
    started_at: minutesFromNow(-300),
    last_used_at: minutesFromNow(-200),
    ended_at: minutesFromNow(-180),
    ended_reason: "idle",
    ...over,
  };
}

let endedPage: Record<string, unknown> = {
  items: [],
  total: 0,
  limit: 25,
  offset: 0,
  window_days: 7,
};

/** The service containers the stub serves; `null` answers 404 (an older server). */
let containersBody: unknown[] | null = [];

/** Route the "Recently ended" read to `endedPage` and the service containers to
 * `containersBody`; everything else to *handler*. */
function serve(handler: (url: string, init?: RequestInit) => Promise<Response>) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    if (url.startsWith(ENDED_URL)) return Promise.resolve(jsonResponse(endedPage));
    if (url.startsWith(CONTAINERS_URL)) {
      return Promise.resolve(
        containersBody === null
          ? jsonResponse({ detail: "Not Found" }, 404)
          : init?.method === "POST"
            ? jsonResponse({ id: "c1", service_id: "svc-1", stopped: true })
            : jsonResponse(containersBody)
      );
    }
    return handler(url, init);
  });
}

function endedCalls(): string[] {
  return fetchStub.mock.calls.map(([url]) => url as string).filter((u) => u.startsWith(ENDED_URL));
}

function listCalls(): number {
  return fetchStub.mock.calls.filter(
    ([url, init]) =>
      url === LIST_URL && ((init as RequestInit | undefined)?.method ?? "GET") === "GET"
  ).length;
}

function stopCalls(): string[] {
  return fetchStub.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "POST")
    .map(([url]) => url as string);
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <SandboxesPageInner />
    </AuthProvider>
  );
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(NOW);
  fetchStub.mockReset();
  pushMock.mockReset();
  endedPage = { items: [], total: 0, limit: 25, offset: 0, window_days: 7 };
  containersBody = [];
  localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("SandboxesPageInner", () => {
  it("links back to the Environments page", async () => {
    serve(() => Promise.resolve(json([])));
    renderPage();
    expect(await screen.findByRole("link", { name: /Back to Environments/ })).toHaveAttribute(
      "href",
      "/admin/tools/environments"
    );
  });

  it("lists each live sandbox: who, what uses it, status, times and when it ends", async () => {
    serve(() =>
      Promise.resolve(
        jsonResponse([
          session(),
          session({
            id: "s2",
            owner_kind: "automation_run",
            status: "starting",
            user: { id: "u2", email: "bob@example.com", display_name: "Bob" },
            // Lifetime ends first.
            idle_expires_at: minutesFromNow(14),
            lifetime_expires_at: minutesFromNow(5),
          }),
        ])
      )
    );
    renderPage();

    const [link] = await screen.findAllByRole("link", { name: "Python sandbox" });
    // The environment name opens the sandbox's View page.
    expect(link).toHaveAttribute("href", "/admin/tools/environments/sandboxes/s1");
    const table = screen.getByRole("table", { name: "Running sandboxes" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(
      expect.arrayContaining([
        "Environment",
        "User",
        "Used by",
        "Status",
        "Started",
        "Last used",
        "Ends",
      ])
    );
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Ada Lovelace");
    expect(rows[0]).toHaveTextContent("ada@example.com");
    expect(rows[0]).toHaveTextContent("Conversation");
    expect(rows[0]).toHaveTextContent("Running");
    expect(rows[0]).toHaveTextContent("30 minutes ago");
    expect(rows[0]).toHaveTextContent("3 minutes ago");
    expect(rows[0]).toHaveTextContent("in 12 minutes");
    expect(rows[1]).toHaveTextContent("Automation run");
    expect(rows[1]).toHaveTextContent("Starting");
    expect(rows[1]).toHaveTextContent("in 5 minutes");
    expect(within(rows[1]).getByText("in 5 minutes")).toHaveAttribute(
      "title",
      "Ends at the environment's maximum lifetime"
    );
    expect(screen.queryByText("c1")).not.toBeInTheDocument();
  });

  it("says no sandboxes are running when there are none", async () => {
    serve(() => Promise.resolve(jsonResponse([])));
    renderPage();
    expect(await screen.findByText("No sandboxes are running.")).toBeInTheDocument();
  });

  it("refreshes every 10 seconds, one read at a time", async () => {
    let release: (() => void) | undefined;
    let calls = 0;
    serve(() => {
      calls += 1;
      if (calls === 1) {
        // The first read is slow.
        return new Promise<Response>((resolve) => {
          release = () => resolve(jsonResponse([session()]));
        });
      }
      return Promise.resolve(jsonResponse([session(), session({ id: "s9" })]));
    });
    renderPage();
    await advance(1);
    expect(listCalls()).toBe(1);

    // A minute passes while the first read is still running: no pile-up.
    await advance(60_000);
    expect(listCalls()).toBe(1);

    await act(async () => {
      release?.();
    });
    await screen.findByRole("link", { name: "Python sandbox" });
    // The next read waits 10 s after the previous one FINISHED.
    await advance(9_000);
    expect(listCalls()).toBe(1);
    await advance(1_500);
    await waitFor(() => expect(listCalls()).toBe(2));
    await waitFor(() =>
      expect(
        within(screen.getByRole("table", { name: "Running sandboxes" })).getAllByRole("row")
      ).toHaveLength(3)
    );
    await advance(10_500);
    expect(listCalls()).toBe(3);
  });

  it("backs off after errors, keeps the last rows, and recovers", async () => {
    let mode: "ok" | "fail" = "ok";
    serve(() =>
      Promise.resolve(
        mode === "ok" ? jsonResponse([session()]) : jsonResponse({ detail: "db down" }, 500)
      )
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    mode = "fail";
    await advance(10_500); // read 2: fails
    expect(await screen.findByRole("alert")).toHaveTextContent("db down");
    expect(listCalls()).toBe(2);
    // The rows of the last good read stay on screen.
    expect(screen.getByRole("link", { name: "Python sandbox" })).toBeInTheDocument();
    // The wait doubled: nothing at +10 s, a read at +20 s.
    await advance(10_500);
    expect(listCalls()).toBe(2);
    await advance(10_000);
    expect(listCalls()).toBe(3); // fails again; the wait is now 40 s
    mode = "ok";
    await advance(30_000);
    expect(listCalls()).toBe(3);
    await advance(11_000);
    await waitFor(() => expect(listCalls()).toBe(4));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    // Back to the 10 s interval.
    await advance(10_500);
    expect(listCalls()).toBe(5);
  });

  it("does not claim 'no sandboxes' when the first load failed", async () => {
    serve(() => Promise.resolve(jsonResponse({ detail: "db down" }, 500)));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("db down");
    expect(screen.queryByText("No sandboxes are running.")).not.toBeInTheDocument();
    expect(screen.getByText("The running sandboxes could not be loaded.")).toBeInTheDocument();
  });

  it("treats a 422 on the list (an older backend) like a 404: unavailable, no polling", async () => {
    serve(() =>
      Promise.resolve(jsonResponse({ detail: [{ msg: "value is not a valid uuid" }] }, 422))
    );
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("not available on this server");
    expect(screen.queryByText("No sandboxes are running.")).not.toBeInTheDocument();
    await advance(10 * 60_000);
    expect(listCalls()).toBe(1);
  });

  it("stops polling for good on a 404", async () => {
    serve(() => Promise.resolve(jsonResponse({ detail: "Not Found" }, 404)));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("not available on this server");
    expect(listCalls()).toBe(1);
    await advance(10 * 60_000);
    expect(listCalls()).toBe(1);
  });

  it("stops a sandbox through a plain confirm and refreshes the list", async () => {
    let live = true;
    serve((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        live = false;
        return Promise.resolve(
          jsonResponse({
            id: "s1",
            environment_id: "env-1",
            status: "ended",
            ended_reason: "admin_stopped",
            ended_at: minutesFromNow(0),
            stopped: true,
          })
        );
      }
      return Promise.resolve(jsonResponse(live ? [session()] : []));
    });
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

    await user.click(
      screen.getByRole("button", {
        name: /^Stop the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
      })
    );
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Stop this sandbox? Everything in it is erased; the next call starts a new one."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    // It names the environment, the user and when it started.
    expect(dialog).toHaveTextContent(/Python sandbox · Ada Lovelace · started \d{1,2}:\d{2}/);

    // Cancel: nothing is stopped.
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(stopCalls()).toEqual([]);

    await user.click(
      screen.getByRole("button", {
        name: /^Stop the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
      })
    );
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" })
    );
    await waitFor(() => expect(stopCalls()).toEqual([`${LIST_URL}/s1/stop`]));
    expect(await screen.findByText("No sandboxes are running.")).toBeInTheDocument();
    // The stop also asks for a fresh "Recently ended" page.
    await waitFor(() => expect(endedCalls().length).toBeGreaterThan(1));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("offers Restart background processes only on a sandbox that has them, after a confirm", async () => {
    const restarts: string[] = [];
    serve((url: string, init?: RequestInit) => {
      if (init?.method === "POST" && url.endsWith("/daemons/restart")) {
        restarts.push(url);
        return Promise.resolve(jsonResponse({ id: "s2", daemons: [] }));
      }
      return Promise.resolve(
        jsonResponse([
          session({ has_daemons: false }),
          session({
            id: "s2",
            user: { id: "u2", email: "bo@example.com", display_name: "Bo Peep" },
            has_daemons: true,
          }),
        ])
      );
    });
    renderPage();
    await screen.findAllByRole("link", { name: "Python sandbox" });
    const restartButtons = screen.getAllByRole("button", {
      name: /^Restart background processes of the Python sandbox of /,
    });
    expect(restartButtons).toHaveLength(1);
    expect(restartButtons[0]).toHaveAccessibleName(/of Bo Peep, started/);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

    await user.click(restartButtons[0]);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(/Python sandbox · Bo Peep · started/);
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(restarts).toEqual([]);

    await user.click(restartButtons[0]);
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Restart" })
    );
    await waitFor(() => expect(restarts).toEqual([`${LIST_URL}/s2/daemons/restart`]));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("keeps the confirm open with the server's sentence when the stop fails", async () => {
    serve((_url: string, init?: RequestInit) =>
      Promise.resolve(
        init?.method === "POST"
          ? jsonResponse({ detail: "The runner is unavailable" }, 502)
          : jsonResponse([session()])
      )
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(
      screen.getByRole("button", {
        name: /^Stop the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
      })
    );
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" })
    );
    expect(await screen.findByTestId("stop-sandbox-error")).toHaveTextContent(
      "The runner is unavailable"
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("treats a stop that finds the session gone as stopped", async () => {
    serve((_url: string, init?: RequestInit) =>
      Promise.resolve(
        init?.method === "POST"
          ? jsonResponse({ detail: "Environment session not found" }, 404)
          : jsonResponse([session()])
      )
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(
      screen.getByRole("button", {
        name: /^Stop the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
      })
    );
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" })
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(screen.queryByTestId("stop-sandbox-error")).not.toBeInTheDocument();
  });

  it("does not call a stop 'done' when the stop route itself is missing", async () => {
    serve((_url: string, init?: RequestInit) =>
      Promise.resolve(
        init?.method === "POST"
          ? jsonResponse({ detail: "Not Found" }, 404)
          : jsonResponse([session()])
      )
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: /^Stop the Python sandbox of Ada/ }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" })
    );
    expect(await screen.findByTestId("stop-sandbox-error")).toHaveTextContent(
      "Stopping sandboxes is not available on this server"
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("queues exactly one more read when a stop lands during a read", async () => {
    let calls = 0;
    let release: (() => void) | undefined;
    serve((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        return Promise.resolve(jsonResponse({ id: "s1", stopped: true, status: "ended" }));
      }
      calls += 1;
      if (calls === 2) {
        // The 10 s refresh is slow; the stop is confirmed while it runs.
        return new Promise<Response>((resolve) => {
          release = () => resolve(jsonResponse([session()]));
        });
      }
      return Promise.resolve(jsonResponse(calls === 1 ? [session()] : []));
    });
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(
      screen.getByRole("button", {
        name: /^Stop the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
      })
    );
    const dialog = await screen.findByRole("dialog");

    await advance(10_500); // read 2 starts and hangs
    expect(listCalls()).toBe(2);
    await user.click(within(dialog).getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(stopCalls()).toHaveLength(1));
    // The stop's refresh did not start a second concurrent read.
    expect(listCalls()).toBe(2);

    await act(async () => {
      release?.();
    });
    // One follow-up read straight after, which sees the stop's result.
    await waitFor(() => expect(listCalls()).toBe(3));
    expect(await screen.findByText("No sandboxes are running.")).toBeInTheDocument();
  });

  it("opens a sandbox's View page from its View button, next to Stop", async () => {
    serve(() => Promise.resolve(jsonResponse([session()])));
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    // A real link, so it opens in a new tab like any other.
    const view = screen.getByRole("link", {
      name: /^View the Python sandbox of Ada Lovelace, started \d{1,2}:\d{2}/,
    });
    const stop = screen.getByRole("button", { name: /^Stop the Python sandbox of Ada/ });
    expect(view.parentElement).toBe(stop.parentElement);
    expect(view).toHaveAttribute("href", "/admin/tools/environments/sandboxes/s1");
  });

  it("lists the recently ended sandboxes under the running ones, linked to their View page", async () => {
    endedPage = { items: [endedRow()], total: 1, limit: 25, offset: 0, window_days: 7 };
    serve(() => Promise.resolve(jsonResponse([])));
    renderPage();
    const table = await screen.findByRole("table", { name: "Recently ended sandboxes" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(
      expect.arrayContaining(["Environment", "User", "Used by", "Started", "Ended", "Why"])
    );
    expect(headers).not.toContain("Status");
    const [row] = within(table).getAllByRole("row").slice(1);
    expect(row).toHaveTextContent("Cy Young");
    expect(row).toHaveTextContent("Automation run");
    expect(row).toHaveTextContent("3 hours ago");
    expect(row).toHaveTextContent("It was idle for too long");
    expect(within(row).getByRole("link", { name: "Python sandbox" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/sandboxes/e1"
    );
    expect(within(row).queryByRole("button", { name: /Stop/ })).not.toBeInTheDocument();
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    expect(
      within(row).getByRole("link", { name: /^View the ended Python sandbox/ })
    ).toHaveAttribute("href", "/admin/tools/environments/sandboxes/e1");
    expect(screen.getByText(/ended in the last 7 days/)).toBeInTheDocument();
  });

  it("moves back to the last page when rows age out of the window", async () => {
    const rows = Array.from({ length: 25 }, (_, i) => endedRow({ id: `e${i}` }));
    endedPage = { items: rows, total: 40, limit: 25, offset: 0, window_days: 7 };
    serve(() => Promise.resolve(jsonResponse([])));
    renderPage();
    await screen.findByRole("table", { name: "Recently ended sandboxes" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: /next/i }));
    await waitFor(() => expect(endedCalls()).toContain(`${ENDED_URL}?limit=25&offset=25`));
    // The second page's rows age out: only 20 remain, so page 2 is empty.
    endedPage = { items: [], total: 20, limit: 25, offset: 25, window_days: 7 };
    await advance(10_000);
    await waitFor(() => expect(endedCalls().at(-1)).toBe(`${ENDED_URL}?limit=25&offset=0`));
  });

  it("says nothing ended recently when that is so, and pages with offset", async () => {
    serve(() => Promise.resolve(jsonResponse([])));
    renderPage();
    expect(await screen.findByText("No sandbox has ended in the last 7 days.")).toBeInTheDocument();
    expect(endedCalls()[0]).toBe(`${ENDED_URL}?limit=25&offset=0`);

    const rows = Array.from({ length: 25 }, (_, i) => endedRow({ id: `e${i}` }));
    endedPage = { items: rows, total: 40, limit: 25, offset: 0, window_days: 7 };
    cleanup();
    fetchStub.mockReset();
    serve(() => Promise.resolve(jsonResponse([])));
    renderPage();
    await screen.findByRole("table", { name: "Recently ended sandboxes" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: /next/i }));
    await waitFor(() => expect(endedCalls()).toContain(`${ENDED_URL}?limit=25&offset=25`));
  });

  it("hides the recently ended list when the route is missing (an older backend)", async () => {
    serve(() => Promise.resolve(jsonResponse([session()])));
    const served = fetchStub.getMockImplementation();
    fetchStub.mockImplementation((url: string, init?: RequestInit) =>
      url.startsWith(ENDED_URL)
        ? Promise.resolve(jsonResponse({ detail: [{ msg: "value is not a valid uuid" }] }, 422))
        : (served as (u: string, i?: RequestInit) => Promise<Response>)(url, init)
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    await waitFor(() => expect(endedCalls()).toHaveLength(1));
    await advance(60_000);
    expect(endedCalls()).toHaveLength(1);
    expect(
      screen.queryByRole("table", { name: "Recently ended sandboxes" })
    ).not.toBeInTheDocument();
  });
  describe("service containers", () => {
    function container(over: Record<string, unknown> = {}) {
      return {
        id: "c1",
        service: { id: "svc-1", display_name: "Customer lookup" },
        revision_id: "rev-3",
        image_hash: "img",
        source_hash: "src",
        status: "running",
        published_revision: true,
        revision_number: 3,
        started_at: minutesFromNow(-40),
        last_used_at: minutesFromNow(-2),
        idle_timeout_seconds: 900,
        max_lifetime_seconds: 7200,
        idle_expires_at: minutesFromNow(13),
        lifetime_expires_at: minutesFromNow(80),
        ...over,
      };
    }

    function containerPosts(): string[] {
      return fetchStub.mock.calls
        .filter(
          ([url, init]) =>
            (url as string).startsWith(CONTAINERS_URL) &&
            (init as RequestInit | undefined)?.method === "POST"
        )
        .map(([url]) => url as string);
    }

    it("lists the warm containers below the sandboxes: service, version, status and times", async () => {
      containersBody = [
        container(),
        container({
          id: "c2",
          service: { id: "svc-2", display_name: "Ticket search" },
          published_revision: false,
          revision_number: 2,
          status: "starting",
          idle_expires_at: minutesFromNow(14),
          lifetime_expires_at: minutesFromNow(6),
        }),
      ];
      serve(() => Promise.resolve(jsonResponse([])));
      renderPage();

      const link = await screen.findByRole("link", { name: "Customer lookup" });
      expect(link).toHaveAttribute("href", "/admin/tools/services/svc-1");
      expect(screen.getByRole("heading", { name: "Service containers" })).toBeInTheDocument();
      expect(
        screen.getByText(/Warm containers of services\. A container ends on its own/)
      ).toBeInTheDocument();
      const table = screen.getByRole("table", { name: "Service containers" });
      expect(
        within(table)
          .getAllByRole("columnheader")
          .map((h) => h.textContent)
      ).toEqual(
        expect.arrayContaining(["Service", "Version", "Status", "Started", "Last used", "Ends"])
      );
      const rows = within(table).getAllByRole("row").slice(1);
      expect(rows).toHaveLength(2);
      expect(rows[0]).toHaveTextContent("v3");
      expect(rows[0]).toHaveTextContent("Published");
      expect(rows[0]).toHaveTextContent("Running");
      expect(rows[0]).toHaveTextContent("in 13 minutes");
      expect(rows[1]).toHaveTextContent("v2");
      expect(rows[1]).not.toHaveTextContent("Published");
      expect(rows[1]).toHaveTextContent("Starting");
      // The earlier of the two expiries.
      expect(rows[1]).toHaveTextContent("in 6 minutes");
    });

    it("Stop is a plain confirm that names the service and version, then posts the stop", async () => {
      containersBody = [container()];
      serve(() => Promise.resolve(jsonResponse([])));
      renderPage();
      await screen.findByRole("link", { name: "Customer lookup" });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

      await user.click(
        screen.getByRole("button", { name: "Stop the container of Customer lookup, version 3" })
      );
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent(
        "Stop this container? A call running in it is lost; the next call starts a new one."
      );
      expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();

      await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(containerPosts()).toEqual([]);

      await user.click(
        screen.getByRole("button", { name: "Stop the container of Customer lookup, version 3" })
      );
      await user.click(
        within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" })
      );
      await waitFor(() => expect(containerPosts()).toEqual([`${CONTAINERS_URL}/c1/stop`]));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    });

    it("shows no section on an older server (the route is a 404) and asks once", async () => {
      containersBody = null;
      serve(() => Promise.resolve(jsonResponse([session()])));
      renderPage();
      await screen.findByRole("link", { name: "Python sandbox" });
      await waitFor(() =>
        expect(
          fetchStub.mock.calls.filter(([u]) => (u as string).startsWith(CONTAINERS_URL))
        ).toHaveLength(1)
      );
      expect(screen.queryByRole("heading", { name: "Service containers" })).not.toBeInTheDocument();
      await advance(60_000);
      expect(
        fetchStub.mock.calls.filter(([u]) => (u as string).startsWith(CONTAINERS_URL))
      ).toHaveLength(1);
    });

    it("reads the containers again every 10 seconds", async () => {
      containersBody = [];
      serve(() => Promise.resolve(jsonResponse([])));
      renderPage();
      expect(await screen.findByText("No containers are running.")).toBeInTheDocument();
      containersBody = [container()];
      await advance(10_000);
      expect(await screen.findByRole("link", { name: "Customer lookup" })).toBeInTheDocument();
    });
  });
});
