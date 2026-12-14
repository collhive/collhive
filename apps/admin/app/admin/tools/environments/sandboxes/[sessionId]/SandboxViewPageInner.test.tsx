/**
 * Sociable tests for the admin sandbox View page.
 *
 * Cluster: SandboxViewPageInner → usePolledRead / the section components /
 * DataTable → useClient (real) → fetch (seam). External seams mocked: fetch
 * and time (vitest fake timers).
 *
 * Behaviour verified:
 *   1. A running sandbox: Overview (environment link, older-version flag,
 *      internet, limits, times, user, used by, status), Resources, Processes,
 *      Activity and Files in/out; no Stop, a back link.
 *   2. An ended sandbox: "This sandbox has ended" with when and why, the
 *      stored sections stay, Resources and Processes are not rendered.
 *   3. The page ending while it is open switches to the ended view.
 *   4. The whole page refreshes every 10 s, one read at a time, backing off
 *      on errors and keeping the last good data.
 *   5. An unknown sandbox (404) and a missing route each say so inline and
 *      stop polling; the live parts' states (gone, unavailable, not
 *      configured, starting, one half missing) are inline notes.
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SandboxViewPageInner } from "./SandboxViewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/environments/sandboxes/s1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const NOW = Date.parse("2026-10-21T12:00:00Z");
const URL = "http://localhost:8000/api/admin/tools/environments/sessions/s1";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function at(minutes: number): string {
  return new Date(NOW + minutes * 60_000).toISOString();
}

const LIVE = {
  state: "available",
  message: null,
  resources: {
    cpu_percent: 12.5,
    cpu_limit_cores: 1,
    memory_used_bytes: 300 * 1024 * 1024,
    memory_limit_bytes: 2 * 1024 ** 3,
    disk_used_bytes: 5 * 1024 * 1024,
    disk_limit_bytes: 1024 ** 3,
  },
  processes: [
    { pid: 7, name: "python3", running_seconds: 125, cpu_percent: 3.5, memory_bytes: 4096 * 1024 },
    { pid: 9, name: "bash", running_seconds: 3700, cpu_percent: 0, memory_bytes: 1024 * 1024 },
  ],
  processes_truncated: false,
};

function detail(over: Record<string, unknown> = {}) {
  return {
    id: "s1",
    environment: { id: "env-1", display_name: "Python sandbox" },
    user: { id: "u1", email: "ada@example.com", display_name: "Ada Lovelace" },
    owner_kind: "conversation",
    owner_id: "c1",
    status: "running",
    started_at: at(-30),
    last_used_at: at(-3),
    ended_at: null,
    ended_reason: null,
    definition_hash: "abcdef0123456789abcdef",
    current_definition_hash: "abcdef0123456789abcdef",
    on_older_version: false,
    internet_access: false,
    idle_timeout_seconds: 900,
    max_lifetime_seconds: 7200,
    idle_expires_at: at(12),
    lifetime_expires_at: at(90),
    activity: [
      { at: at(-4), tool: "exec", duration_ms: 1250, status: "error", ok: false },
      { at: at(-10), tool: "convert", duration_ms: 25, status: "success", ok: true },
    ],
    activity_truncated: false,
    files_in: [{ at: at(-20), name: "plan.dxf", size: 2048, via: "message" }],
    files_in_truncated: false,
    files_out: [{ at: at(-5), name: "plan.svg", size: 512 }],
    files_out_truncated: false,
    live: LIVE,
    ...over,
  };
}

function ended(over: Record<string, unknown> = {}) {
  return detail({
    status: "ended",
    ended_at: at(-2),
    ended_reason: "admin_stopped",
    idle_expires_at: null,
    lifetime_expires_at: null,
    live: null,
    ...over,
  });
}

function reads(): number {
  return fetchStub.mock.calls.filter(([url]) => url === URL).length;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <SandboxViewPageInner sessionId="s1" />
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
  localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("SandboxViewPageInner", () => {
  it("shows a running sandbox: overview, resources, processes, activity and files", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(detail())));
    renderPage();

    expect(await screen.findByRole("heading", { name: "Python sandbox" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Back to Running sandboxes/ })).toHaveAttribute(
      "href",
      "/admin/tools/environments/sandboxes"
    );
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeInTheDocument();

    const overview = screen.getByTestId("sandbox-overview");
    expect(within(overview).getByRole("link", { name: "Python sandbox" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/env-1"
    );
    expect(overview).toHaveTextContent("abcdef012345");
    expect(overview).not.toHaveTextContent("Started on an older version");
    expect(overview).toHaveTextContent("Internet accessOff");
    expect(overview).toHaveTextContent("Idle limit15 minutes");
    expect(overview).toHaveTextContent("Lifetime limit2 hours");
    expect(overview).toHaveTextContent("30 minutes ago");
    expect(overview).toHaveTextContent("3 minutes ago");
    expect(overview).toHaveTextContent("Endsin 12 minutes");
    expect(overview).toHaveTextContent("Ada Lovelace");
    expect(overview).toHaveTextContent("ada@example.com");
    expect(overview).toHaveTextContent("Used byConversation");
    expect(overview).toHaveTextContent("Running");
    expect(screen.queryByTestId("sandbox-ended-notice")).not.toBeInTheDocument();

    const resources = screen.getByTestId("sandbox-resources");
    expect(resources).toHaveTextContent("12.5% of 1 CPU");
    expect(resources).toHaveTextContent("300 MB of 2.0 GB");
    expect(resources).toHaveTextContent("5.0 MB of 1.0 GB");
    expect(within(resources).getByRole("meter", { name: "CPU" })).toHaveAttribute("value", "13");

    const processes = within(screen.getByTestId("sandbox-processes")).getByRole("table", {
      name: "Processes",
    });
    const rows = within(processes).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("python3");
    expect(rows[0]).toHaveTextContent("7");
    expect(rows[0]).toHaveTextContent("2 min");
    expect(rows[0]).toHaveTextContent("3.5%");
    expect(rows[0]).toHaveTextContent("4.0 MB");
    expect(rows[1]).toHaveTextContent("1 h 1 min");
    expect(screen.getByTestId("sandbox-processes")).toHaveTextContent("never shown");

    const calls = within(screen.getByTestId("sandbox-activity")).getAllByRole("row").slice(1);
    expect(calls).toHaveLength(2);
    expect(calls[0]).toHaveTextContent("exec");
    expect(calls[0]).toHaveTextContent("1.3 s");
    expect(calls[0]).toHaveTextContent("Error");
    expect(calls[1]).toHaveTextContent("convert");
    expect(calls[1]).toHaveTextContent("25 ms");
    expect(calls[1]).toHaveTextContent("OK");

    const filesIn = within(screen.getByTestId("sandbox-files-in")).getAllByRole("row")[1];
    expect(filesIn).toHaveTextContent("plan.dxf");
    expect(filesIn).toHaveTextContent("2.0 KB");
    expect(filesIn).toHaveTextContent("Attached to a message");
    const filesOut = within(screen.getByTestId("sandbox-files-out")).getAllByRole("row")[1];
    expect(filesOut).toHaveTextContent("plan.svg");
    expect(filesOut).toHaveTextContent("512 B");
    expect(screen.queryByRole("link", { name: /plan\.(dxf|svg)/ })).not.toBeInTheDocument();
  });

  it("flags a sandbox that started on an older version of its environment", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(jsonResponse(detail({ on_older_version: true, internet_access: true })))
    );
    renderPage();
    const overview = await screen.findByTestId("sandbox-overview");
    expect(overview).toHaveTextContent("Started on an older version of this environment");
    expect(overview).toHaveTextContent("Internet accessOn");
  });

  it("names how a file came in: import_attachment", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          detail({ files_in: [{ at: at(-20), name: "x.csv", size: 1, via: "import_attachment" }] })
        )
      )
    );
    renderPage();
    expect(await screen.findByTestId("sandbox-files-in")).toHaveTextContent("import_attachment");
  });

  it("shows an ended sandbox: when and why, the stored records, no live parts", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(ended())));
    renderPage();
    const notice = await screen.findByTestId("sandbox-ended-notice");
    expect(notice).toHaveTextContent("This sandbox has ended");
    expect(notice).toHaveTextContent("2 minutes ago");
    expect(notice).toHaveTextContent("An administrator stopped it");
    expect(screen.getByTestId("sandbox-overview")).toHaveTextContent("Ended");
    expect(screen.getByTestId("sandbox-overview")).not.toHaveTextContent("Ends");
    expect(screen.getByTestId("sandbox-activity")).toBeInTheDocument();
    expect(screen.getByTestId("sandbox-files")).toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-resources")).not.toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-processes")).not.toBeInTheDocument();
  });

  it("switches to the ended view when the sandbox ends while the page is open", async () => {
    let state: "running" | "ended" = "running";
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(state === "running" ? detail() : ended({ ended_reason: "idle" }))
      )
    );
    renderPage();
    expect(await screen.findByTestId("sandbox-resources")).toBeInTheDocument();
    state = "ended";
    await advance(10_500);
    expect(await screen.findByTestId("sandbox-ended-notice")).toHaveTextContent(
      "It was idle for too long"
    );
    expect(screen.queryByTestId("sandbox-resources")).not.toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-processes")).not.toBeInTheDocument();
  });

  it("refreshes the whole page every 10 seconds, one read at a time", async () => {
    let release: (() => void) | undefined;
    let calls = 0;
    fetchStub.mockImplementation(() => {
      calls += 1;
      if (calls === 1) {
        return new Promise<Response>((resolve) => {
          release = () => resolve(jsonResponse(detail()));
        });
      }
      return Promise.resolve(
        jsonResponse(
          detail({
            activity: [{ at: at(-1), tool: "later", duration_ms: 1, status: "success", ok: true }],
          })
        )
      );
    });
    renderPage();
    await advance(1);
    expect(reads()).toBe(1);
    await advance(60_000);
    expect(reads()).toBe(1); // no pile-up behind a slow read
    await act(async () => {
      release?.();
    });
    await screen.findByTestId("sandbox-overview");
    await advance(9_000);
    expect(reads()).toBe(1);
    await advance(1_500);
    await waitFor(() => expect(reads()).toBe(2));
    expect(await screen.findByText("later")).toBeInTheDocument();
    await advance(10_500);
    expect(reads()).toBe(3);
  });

  it("backs off after errors, keeps the last data, and recovers", async () => {
    let mode: "ok" | "fail" = "ok";
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        mode === "ok" ? jsonResponse(detail()) : jsonResponse({ detail: "db down" }, 500)
      )
    );
    renderPage();
    await screen.findByTestId("sandbox-overview");
    mode = "fail";
    await advance(10_500);
    expect(await screen.findByRole("alert")).toHaveTextContent("db down");
    expect(screen.getByTestId("sandbox-overview")).toBeInTheDocument(); // last good data stays
    await advance(10_500);
    expect(reads()).toBe(2); // the wait doubled
    await advance(10_000);
    expect(reads()).toBe(3);
    mode = "ok";
    await advance(41_000);
    await waitFor(() => expect(reads()).toBe(4));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("says an unknown sandbox was not found, and stops asking", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(jsonResponse({ detail: "Environment session not found" }, 404))
    );
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("This sandbox was not found");
    expect(screen.getByRole("link", { name: /Back to Running sandboxes/ })).toBeInTheDocument();
    await advance(10 * 60_000);
    expect(reads()).toBe(1);
  });

  it("treats an id that is not a UUID (a 422) as not found, and stops asking", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(jsonResponse({ detail: [{ msg: "value is not a valid uuid" }] }, 422))
    );
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("This sandbox was not found");
    await advance(10 * 60_000);
    expect(reads()).toBe(1);
  });

  it("shows the sandbox's own limits and internet from the runner, else labels the fallback", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          detail({
            live: {
              ...LIVE,
              settings: {
                idle_timeout_seconds: 300,
                max_lifetime_seconds: 3600,
                internet_access: true,
              },
            },
          })
        )
      )
    );
    const { unmount } = renderPage();
    const overview = await screen.findByTestId("sandbox-overview");
    expect(overview).toHaveTextContent("Internet accessOn");
    expect(overview).toHaveTextContent("Idle limit5 minutes");
    expect(overview).toHaveTextContent("Lifetime limit1 hour");
    expect(overview).not.toHaveTextContent("environment's current setting");
    unmount();

    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(detail())));
    renderPage();
    const fallback = await screen.findByTestId("sandbox-overview");
    expect(fallback).toHaveTextContent("Internet accessOff");
    expect(fallback.textContent?.match(/environment's current setting/g)).toHaveLength(3);
  });

  it("labels the fallback fields of an ended sandbox", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(ended())));
    renderPage();
    const overview = await screen.findByTestId("sandbox-overview");
    expect(overview.textContent?.match(/environment's current setting/g)).toHaveLength(3);
  });

  it("stops reading an ended sandbox once its activity window has passed", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(ended({ ended_at: at(-10) }))));
    renderPage();
    await screen.findByRole("heading", { name: "Python sandbox" });
    await advance(5 * 60_000);
    expect(reads()).toBe(1);
  });

  it("keeps reading an ended sandbox inside its activity window, then stops", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(jsonResponse(ended({ ended_at: new Date(NOW - 30_000).toISOString() })))
    );
    renderPage();
    await screen.findByRole("heading", { name: "Python sandbox" });
    await advance(10_000);
    expect(reads()).toBe(2);
    await advance(2 * 60_000);
    const settled = reads();
    await advance(5 * 60_000);
    expect(reads()).toBe(settled);
    expect(settled).toBeLessThanOrEqual(15);
  });

  it("pauses while the tab is hidden and reads at once when it is visible again", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse(detail())));
    renderPage();
    await screen.findByRole("heading", { name: "Python sandbox" });
    expect(reads()).toBe(1);
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    try {
      await advance(60_000);
      expect(reads()).toBe(1);
      hidden.mockReturnValue(false);
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await waitFor(() => expect(reads()).toBe(2));
    } finally {
      hidden.mockRestore();
    }
  });

  it("says the page is unavailable when the route is missing (an older backend)", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse({ detail: "Not Found" }, 404)));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("not available on this server");
    await advance(10 * 60_000);
    expect(reads()).toBe(1);
  });

  it("does not show a first-load failure as a sandbox", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse({ detail: "db down" }, 500)));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("db down");
    expect(screen.queryByTestId("sandbox-overview")).not.toBeInTheDocument();
  });

  it.each([
    ["gone", "The sandbox is no longer running on the runner."],
    ["unavailable", "The sandbox runner could not be asked."],
    ["not_configured", "No sandbox runner is configured on this server."],
    ["starting", "The sandbox is starting"],
  ])("shows the %s live state as an inline note, not an error", async (state, text) => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          detail({
            live: {
              state,
              message: null,
              resources: null,
              processes: null,
              processes_truncated: false,
            },
          })
        )
      )
    );
    renderPage();
    const resources = await screen.findByTestId("sandbox-resources");
    expect(within(resources).getByTestId("sandbox-live-note")).toHaveTextContent(text);
    expect(
      within(screen.getByTestId("sandbox-processes")).getByTestId("sandbox-live-note")
    ).toHaveTextContent(text);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("meter")).not.toBeInTheDocument();
    // The stored sections still show.
    expect(screen.getByTestId("sandbox-activity")).toBeInTheDocument();
  });

  it("shows the half of the live reading that could be read, with a note for the other", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          detail({
            live: {
              ...LIVE,
              processes: null,
              message: "Processes could not be read: The sandbox runner did not answer in time.",
            },
          })
        )
      )
    );
    renderPage();
    const resources = await screen.findByTestId("sandbox-resources");
    expect(resources).toHaveTextContent("12.5% of 1 CPU");
    expect(screen.getByTestId("sandbox-processes")).toHaveTextContent(
      "Processes could not be read"
    );
    expect(
      within(screen.getByTestId("sandbox-processes")).queryByRole("table")
    ).not.toBeInTheDocument();
  });

  it("says when the disk could not be read, and when a list is cut short", async () => {
    fetchStub.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          detail({
            live: {
              ...LIVE,
              resources: { ...LIVE.resources, disk_used_bytes: null, disk_limit_bytes: null },
              processes_truncated: true,
            },
            activity_truncated: true,
            files_in_truncated: true,
          })
        )
      )
    );
    renderPage();
    expect(await screen.findByText("Disk use could not be read.")).toBeInTheDocument();
    expect(screen.getByText("Showing the first 2 processes.")).toBeInTheDocument();
    expect(screen.getByText("Showing the latest 2 calls.")).toBeInTheDocument();
    expect(screen.getByText("Showing the latest 1 files.")).toBeInTheDocument();
  });
});
