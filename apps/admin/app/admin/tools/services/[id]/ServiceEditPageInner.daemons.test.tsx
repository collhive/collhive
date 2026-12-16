/**
 * Sociable tests for a service's Daemons section on the Status tab of
 * `/admin/tools/services/[id]`, and the daemon changes in the Publish confirm.
 *
 * Cluster: ServiceEditPageInner -> ServiceStatusTab / ServiceDaemonsSection /
 * ServiceDaemonRow / RestartServiceDaemonsModal (ConfirmModal) -> usePolledRead ->
 * useClient (real) -> fetch (seam). External seams mocked: fetch, next/navigation,
 * time (vitest fake timers).
 *
 * Behaviour verified:
 *   1. The section renders only when the published version or the draft has daemons.
 *   2. Each daemon: name, command, ready check, limits, a state badge, the restart count and
 *      last exit code; the shared-by-everyone sentence.
 *   3. A given-up daemon says so and when it clears.
 *   4. The log is collapsed until asked for, then monospace; Refresh re-reads.
 *   5. Restart daemons is a plain yes/no confirm that posts the restart and re-reads.
 *   6. The draft's daemons are listed as the draft's; a runner that cannot be asked is shown.
 *   7. Reads every 10 s only while the tab is open.
 *   8. The Publish confirm lists the daemon changes.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  loadedPageBudget,
  nav,
  revision,
  routeFetch,
  service,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1");
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;

const WEB = {
  name: "web",
  command: ["/srv/run.sh", "--port", "8888"],
  ready: { port: 8888, command: null, timeout_seconds: 30 },
  restart: "on_failure",
  memory_mib: 256,
  max_processes: 64,
  env: null,
};
const IDX = { ...WEB, name: "idx", ready: null, restart: "never" };

function status(over: Record<string, unknown> = {}) {
  return {
    state: "ready",
    restart_count: 0,
    last_exit_code: null,
    log_tail: "",
    failed: false,
    failed_until: null,
    ...over,
  };
}

function daemons(over: Record<string, unknown> = {}) {
  return {
    service_id: "svc-1",
    revision_number: 1,
    daemons: [
      { definition: WEB, ...status({ log_tail: "listening on 8888\nGET /ping 200\n" }) },
      {
        definition: IDX,
        ...status({ state: "restarting", restart_count: 2, last_exit_code: 137 }),
      },
    ],
    draft_daemons: null,
    container_running: true,
    live_error: null,
    ...over,
  };
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=status");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

let restoreAsyncBudget = () => {};
beforeAll(() => {
  installReplaceState();
  restoreAsyncBudget = loadedPageBudget();
});
afterAll(() => restoreAsyncBudget());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("Daemons section", () => {
  it("renders nothing for a service without daemons", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons({ daemons: [], draft_daemons: null }),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    await screen.findByText("No containers are running.");
    await waitFor(() =>
      expect(calls(fetchStub, "GET", `${SVC}/daemons`).length).toBeGreaterThan(0)
    );
    expect(screen.queryByTestId("service-daemons")).not.toBeInTheDocument();
  });

  it("lists each daemon with what it declares, its state, restarts and the shared note", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons(),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    const section = await screen.findByTestId("service-daemons");
    expect(section).toHaveTextContent("shared by every employee of the service");
    const web = within(await screen.findByTestId("service-daemon-web"));
    expect(web.getByText("Ready")).toBeInTheDocument();
    expect(web.getByText("/srv/run.sh --port 8888")).toBeInTheDocument();
    expect(web.getByText("port 8888, up to 30 s")).toBeInTheDocument();
    expect(web.getByText(/256 MiB memory, 64 processes, restarted on failure/)).toBeInTheDocument();
    expect(web.getByText(/0 restarts/)).toBeInTheDocument();
    const idx = within(screen.getByTestId("service-daemon-idx"));
    expect(idx.getByText("Restarting")).toBeInTheDocument();
    expect(idx.getByText(/2 restarts · last exit code 137/)).toBeInTheDocument();
    expect(idx.getByText("none (ready once started)")).toBeInTheDocument();
    expect(idx.getByText(/never restarted/)).toBeInTheDocument();
    expect(section).toHaveTextContent("Version 1, running now.");
  });

  it("says when CollHive gave up on a daemon and when that ends", async () => {
    const until = new Date(Date.now() + 25 * 60_000).toISOString();
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () =>
        daemons({
          daemons: [
            {
              definition: WEB,
              ...status({ state: "exhausted", failed: true, failed_until: until }),
            },
          ],
        }),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    const notice = await screen.findByTestId("service-daemon-failed-web");
    expect(notice).toHaveTextContent("gave up on this daemon");
    expect(notice).toHaveTextContent("It is retried in 25 minutes");
    expect(notice).not.toHaveTextContent("until");
    expect(
      within(screen.getByTestId("service-daemon-web")).getByText("Out of restarts")
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("service-daemon-web")).getByText("Failed")
    ).toBeInTheDocument();
  });

  it("keeps the log collapsed until asked, shows it monospace and Refresh re-reads", async () => {
    let reads = 0;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => {
        reads += 1;
        return daemons();
      },
      [`GET ${BASE}/containers`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    const web = within(await screen.findByTestId("service-daemon-web"));
    expect(screen.queryByTestId("service-daemon-log-web")).not.toBeInTheDocument();
    const toggle = web.getByRole("button", { name: "Show log" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    const log = await screen.findByTestId("service-daemon-log-web");
    expect(log).toHaveTextContent("listening on 8888");
    expect(screen.getByTestId("service-daemon-log-note-web")).toHaveTextContent(
      "Every admin sees this log"
    );
    expect(log.tagName).toBe("PRE");
    expect(log.className).toContain("font-mono");
    expect(web.getByRole("button", { name: "Hide log" })).toHaveAttribute("aria-expanded", "true");
    const before = reads;
    await user.click(web.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(reads).toBeGreaterThan(before));
    await user.click(web.getByRole("button", { name: "Hide log" }));
    expect(screen.queryByTestId("service-daemon-log-web")).not.toBeInTheDocument();
  });

  it("restarts the daemons after a plain confirm and re-reads", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons(),
      [`POST ${SVC}/daemons/restart`]: () => ({ service_id: "svc-1", containers_ended: 1 }),
      [`GET ${BASE}/containers`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Restart daemons" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("a call running in one is lost");
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    expect(calls(fetchStub, "POST")).toEqual([]);
    const readsBefore = calls(fetchStub, "GET", `${SVC}/daemons`).length;
    await user.click(within(dialog).getByRole("button", { name: "Restart" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchStub, "POST").map((c) => c.path)).toEqual([`${SVC}/daemons/restart`]);
    await waitFor(() =>
      expect(calls(fetchStub, "GET", `${SVC}/daemons`).length).toBeGreaterThan(readsBefore)
    );
  });

  it("Cancel restarts nothing and a refusal stays in the dialog", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons(),
      [`POST ${SVC}/daemons/restart`]: () =>
        new Response(JSON.stringify({ detail: "Nope" }), { status: 500 }),
      [`GET ${BASE}/containers`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Restart daemons" }));
    let dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(calls(fetchStub, "POST")).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Restart daemons" }));
    dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Restart" }));
    expect(await within(dialog).findByTestId("restart-daemons-error")).toBeInTheDocument();
  });

  it("lists the draft's daemons as the draft's, and says nothing runs before a publish", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ published_revision: null, published_at: null }),
      [`GET ${SVC}/daemons`]: () =>
        daemons({
          revision_number: null,
          daemons: [],
          draft_daemons: [WEB],
          container_running: false,
        }),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    const draft = await screen.findByTestId("service-daemons-draft");
    expect(draft).toHaveTextContent("Nothing is published yet");
    expect(draft).toHaveTextContent("/srv/run.sh --port 8888");
    expect(screen.queryByRole("button", { name: "Restart daemons" })).not.toBeInTheDocument();
  });

  it("lists a different draft beside the published daemons", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons({ draft_daemons: [WEB, IDX] }),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    const draft = await screen.findByTestId("service-daemons-draft");
    expect(draft).toHaveTextContent("The draft declares different daemons");
    expect(screen.getByRole("button", { name: "Restart daemons" })).toBeInTheDocument();
  });

  it("shows why the live state is unknown when the runner cannot be asked", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () =>
        daemons({
          live_error: "The sandbox runner could not be reached, so the live state is unknown.",
          daemons: [{ definition: WEB, ...status({ state: "unknown" }) }],
        }),
      [`GET ${BASE}/containers`]: () => [],
    });
    renderPage();
    expect(await screen.findByTestId("service-daemons-live-error")).toHaveTextContent(
      "could not be reached"
    );
    expect(
      within(screen.getByTestId("service-daemon-web")).getByText("Unknown")
    ).toBeInTheDocument();
  });

  it("re-reads every 10 seconds only while the Status tab is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/daemons`]: () => daemons(),
      [`GET ${BASE}/containers`]: () => [],
    });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    renderPage();
    await screen.findByTestId("service-daemons");
    const reads = () => calls(fetchStub, "GET", `${SVC}/daemons`).length;
    const first = reads();
    await vi.advanceTimersByTimeAsync(4_900);
    expect(reads()).toBe(first);
    await vi.advanceTimersByTimeAsync(5_200);
    expect(reads()).toBeGreaterThan(first);
    await user.click(screen.getByRole("tab", { name: "Code" }));
    const afterLeaving = reads();
    await vi.advanceTimersByTimeAsync(40_000);
    expect(reads()).toBe(afterLeaving);
  });
});

describe("Publish confirm: daemon changes", () => {
  it("lists the daemons a version adds, removes or changes against the published one", async () => {
    const v1 = revision();
    const v2 = revision({ id: "rev-2", number: 2, source_hash: "fedcba9876543210fedcba" });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${SVC}/revisions/rev-1`]: () => ({
        ...v1,
        source: "",
        tools: [],
        daemons: [WEB, { ...IDX, name: "old" }],
        published: true,
      }),
      [`GET ${SVC}/revisions/rev-2`]: () => ({
        ...v2,
        source: "",
        tools: [],
        daemons: [{ ...WEB, memory_mib: 512 }, IDX],
        published: false,
      }),
      [`GET ${BASE}/containers`]: () => [],
      [`GET ${SVC}/daemons`]: () => daemons({ daemons: [] }),
    });
    nav.set("tab=code");
    const user = userEvent.setup();
    localStorage.setItem("collhive_token", "test-token");
    render(
      <AuthProvider>
        <ServiceEditPageInner serviceId="svc-1" />
      </AuthProvider>
    );
    await user.click(await screen.findByRole("button", { name: "Publish" }));
    const dialog = await screen.findByRole("dialog");
    const changes = await within(dialog).findByTestId("publish-daemon-changes");
    expect(changes).toHaveTextContent("Added: idx");
    expect(changes).toHaveTextContent("Removed: old");
    expect(changes).toHaveTextContent("Changed: web");
    expect(changes).toHaveTextContent("shared by every employee");
  });
});
