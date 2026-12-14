/**
 * Sociable tests for the edit page's "Image and test" card.
 *
 * Cluster: EnvironmentImageStatusSlot → useJobPolling, EnvironmentStatusBadges,
 * LatestJob, BuildLogTail, TestCheckResults, EnvironmentJobHistory,
 * DataTable, Btn → useClient (real) → fetch (seam). External seams mocked:
 * fetch (a small in-memory server below) and time (vitest fake timers).
 *
 * Behaviour verified:
 *   1. On load: both badges with a stale reason, the latest build's error
 *      and collapsible log, the latest test's per-check results; nothing
 *      is announced.
 *   2. Build: POST, then a poll every 2 s while queued / running, the
 *      button showing the state (disabled); on the terminal state the
 *      polling stops, the badges and history re-read, each change is
 *      announced once.
 *   3. Test: the same, ending with the checks table.
 *   4. A job already running when the page opens is polled without a click.
 *   5. Polling stops on unmount, and after the cap (then "Check again").
 *   6. A refused POST shows inline and re-enables the button.
 *   7. History: the last 10 builds and tests with outcome and duration.
 *   8. A new environment from the page (a save) is adopted.
 */
import type { ExecutionEnvironmentResponse } from "@collhive/types";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  ENVIRONMENT_JOB_POLL_INTERVAL_MS,
  ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS,
  jobPollDelay,
} from "@/lib/environmentJobs";
import { EnvironmentImageStatusSlot } from "./EnvironmentImageStatusSlot";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/environments/env-1",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const BASE = "/api/admin/tools/environments/env-1";
const T0 = "2026-10-13T10:00:00Z";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

type Json = Record<string, unknown>;

function build(over: Json = {}): Json {
  return {
    id: "b1",
    environment_id: "env-1",
    image_hash: "h1",
    status: "succeeded",
    error: null,
    requested_by: null,
    created_at: T0,
    started_at: T0,
    finished_at: "2026-10-13T10:01:05Z",
    ...over,
  };
}

function buildDetail(over: Json = {}): Json {
  return {
    ...build(over),
    base_image: "debian:trixie-slim",
    packages: ["git"],
    image: "collhive-env/env-1:h1",
    image_id: null,
    log_tail: null,
    image_removed_at: null,
    ...over,
  };
}

function testRun(over: Json = {}): Json {
  return {
    id: "t1",
    environment_id: "env-1",
    status: "passed",
    image_hash: "h1",
    definition_fingerprint: "f1",
    error: null,
    requested_by: null,
    created_at: T0,
    started_at: T0,
    finished_at: "2026-10-13T10:00:30Z",
    ...over,
  };
}

const CHECKS = [
  { check: "build", name: "image", ok: true, detail: "" },
  { check: "sandbox", name: "start", ok: true, detail: "" },
  { check: "tool", name: "render", ok: false, detail: "no executable file by that name" },
  { check: "exec", name: "exec", ok: true, detail: "" },
  { check: "files", name: "write_file / read_file", ok: true, detail: "" },
];

function environment(over: Json = {}): Json {
  return {
    id: "env-1",
    name: "render-box",
    display_name: "Render box",
    enabled: true,
    base_image: "debian:trixie-slim",
    packages: ["git"],
    python_enabled: false,
    node_enabled: false,
    pip_packages: [],
    npm_packages: [],
    allow_install_scripts: false,
    internet_access: false,
    exec_tool_enabled: true,
    idle_timeout_seconds: 900,
    max_lifetime_seconds: 7200,
    max_instances: 2,
    helper_max_count: 20,
    helper_max_bytes: 65536,
    tools: [],
    manifest_tool_names: [],
    image_hash: "h1",
    image_status: "none",
    latest_build: null,
    definition_fingerprint: "f1",
    test_status: "untested",
    latest_test: null,
    created_at: T0,
    updated_at: T0,
    ...over,
  };
}

/**
 * The in-memory server. A job's reads are a queue: each GET returns the
 * head and drops it while more remain, so a test scripts queued → running
 * → succeeded as three reads.
 */
interface Server {
  env: Json;
  builds: Json[];
  tests: Json[];
  buildReads: Record<string, Json[]>;
  testReads: Record<string, Json[]>;
  onPostBuild?: () => Response;
  onPostTest?: () => Response;
  /** Answer a request first, e.g. with a promise the test resolves later. */
  intercept?: (method: string, path: string) => Promise<Response> | undefined;
}

/** A read-queue entry that answers with an error status instead of a job. */
function failing(status: number, detail = "boom"): Json {
  return { __status: status, detail };
}

function deferred() {
  let resolve: (r: Response) => void = () => {};
  const promise = new Promise<Response>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

let server: Server;

function readQueue(queue: Json[] | undefined): Response {
  if (!queue || queue.length === 0) return jsonResponse({ detail: "not found" }, 404);
  const head = queue[0];
  if (queue.length > 1) queue.shift();
  if (typeof head.__status === "number")
    return jsonResponse({ detail: head.detail }, head.__status);
  return jsonResponse(head);
}

function calls(method: string, suffix: string): number {
  return fetchStub.mock.calls.filter(([url, init]) => {
    const m = ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase();
    return m === method && String(url).endsWith(suffix);
  }).length;
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fetchStub.mockReset();
  localStorage.clear();
  server = { env: environment(), builds: [], tests: [], buildReads: {}, testReads: {} };
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const path = new URL(url).pathname;
    const intercepted = server.intercept?.(method, path);
    if (intercepted) return intercepted;
    if (path === BASE && method === "GET") return Promise.resolve(jsonResponse(server.env));
    if (path === `${BASE}/builds`) return Promise.resolve(jsonResponse(server.builds));
    if (path === `${BASE}/tests`) return Promise.resolve(jsonResponse(server.tests));
    if (path === `${BASE}/build` && method === "POST" && server.onPostBuild) {
      return Promise.resolve(server.onPostBuild());
    }
    if (path === `${BASE}/test` && method === "POST" && server.onPostTest) {
      return Promise.resolve(server.onPostTest());
    }
    const one = /\/(builds|tests)\/([^/]+)$/.exec(path);
    if (one && method === "GET") {
      return Promise.resolve(
        readQueue((one[1] === "builds" ? server.buildReads : server.testReads)[one[2]])
      );
    }
    return Promise.resolve(jsonResponse({ detail: `unrouted ${method} ${path}` }, 500));
  });
});

afterEach(() => {
  vi.useRealTimers();
});

function renderSlot(env: Json = server.env) {
  localStorage.setItem("collhive_token", "test-token");
  const ui = (e: Json) => (
    <AuthProvider>
      <EnvironmentImageStatusSlot environment={e as unknown as ExecutionEnvironmentResponse} />
    </AuthProvider>
  );
  const result = render(ui(env));
  return { ...result, rerenderWith: (e: Json) => result.rerender(ui(e)) };
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function announcer(kind: "build" | "test" = "build") {
  return screen.getByTestId(`environment-${kind}-announcer`);
}

function slot() {
  return screen.getByTestId("environment-status-slot");
}

describe("EnvironmentImageStatusSlot", () => {
  it("shows the badges, the latest build's error and log, and the latest test's checks", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const failedBuild = build({ status: "failed", error: "apt-get exited 100" });
    const failedTest = testRun({ status: "failed", error: "1 check failed" });
    server.env = environment({
      image_status: "failed",
      latest_build: failedBuild,
      test_status: "stale",
      latest_test: failedTest,
    });
    server.buildReads.b1 = [
      buildDetail({ status: "failed", error: "apt-get exited 100", log_tail: "Step 1/2\nE: oops" }),
    ];
    server.testReads.t1 = [{ ...failedTest, build_id: "b1", results: CHECKS }];
    renderSlot();

    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("Build failed");
    expect(within(slot()).getByTestId("environment-test-badge")).toHaveTextContent(
      "Test out of date"
    );
    expect(
      within(slot()).getByText("The definition changed since the last test.")
    ).toBeInTheDocument();
    expect(
      within(slot()).getByText("The last build of this definition failed.")
    ).toBeInTheDocument();

    const latestBuild = screen.getByTestId("environment-latest-build");
    expect(latestBuild).toHaveTextContent("Failed");
    expect(latestBuild).toHaveTextContent("took 1m 5s");
    expect(within(latestBuild).getByText("apt-get exited 100")).toBeInTheDocument();

    const showLog = await within(latestBuild).findByRole("button", { name: "Show log" });
    expect(showLog).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("environment-build-log")).toBeNull();
    await user.click(showLog);
    const log = screen.getByTestId("environment-build-log");
    expect(log.tagName).toBe("PRE");
    expect(log).toHaveTextContent("E: oops");
    expect(log.className).toContain("font-mono");
    // Bounded and scrollable: a labelled region the log sits in.
    const region = screen.getByRole("region", { name: "Build log" });
    expect(region).toContainElement(log);
    expect(region.className).toContain("max-h-64");
    expect(region.className).toContain("overflow-auto");
    const hideLog = within(latestBuild).getByRole("button", { name: "Hide log" });
    expect(hideLog).toHaveAttribute("aria-expanded", "true");
    expect(hideLog).toHaveAttribute("aria-controls", region.id);
    await user.click(hideLog);
    expect(screen.queryByTestId("environment-build-log")).toBeNull();

    const checks = await screen.findByRole("table", { name: "Test checks" });
    const rows = within(checks).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent("Build");
    expect(rows[0]).toHaveTextContent("✓ Passed");
    expect(rows[2]).toHaveTextContent("Tool");
    expect(rows[2]).toHaveTextContent("render");
    expect(rows[2]).toHaveTextContent("✗ Failed");
    expect(rows[2]).toHaveTextContent("no executable file by that name");
    expect(rows[4]).toHaveTextContent("Files");

    // Loading the page is not a change: nothing is announced.
    expect(announcer("build")).toHaveTextContent("");
    expect(announcer("test")).toHaveTextContent("");
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(within(slot()).getByRole("button", { name: "Test" })).toBeEnabled();
  });

  it("names the package that broke a pip install, with the full log one click away", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const message =
      "pip: pandas==3.1.0: no matching version (wheels only: install scripts are off)";
    server.env = environment({
      python_enabled: true,
      pip_packages: ["pandas==3.1.0"],
      image_status: "failed",
      latest_build: build({ status: "failed", error: message }),
    });
    server.buildReads.b1 = [
      buildDetail({
        status: "failed",
        error: message,
        log_tail: "ERROR: No matching distribution found for pandas==3.1.0",
      }),
    ];
    renderSlot();

    const latestBuild = screen.getByTestId("environment-latest-build");
    expect(latestBuild).toHaveTextContent("Failed");
    expect(within(latestBuild).getByText(message)).toBeInTheDocument();
    await user.click(await within(latestBuild).findByRole("button", { name: "Show log" }));
    expect(screen.getByTestId("environment-build-log")).toHaveTextContent(
      "No matching distribution found for pandas==3.1.0"
    );
    // No versions are shown for an image that was not built.
    expect(screen.queryByTestId("environment-installed-packages")).toBeNull();
  });

  it("says the previous image is still in use next to the failure and its log", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const message = "pip: pandas==3.1.0: no matching version";
    server.env = environment({
      image_status: "failed",
      latest_build: build({ status: "failed", error: message }),
      using_previous_build: true,
      active_build: build({ id: "b0", status: "succeeded", created_at: "2026-10-12T10:00:00Z" }),
    });
    server.buildReads.b1 = [
      buildDetail({
        status: "failed",
        error: message,
        log_tail: "ERROR: No matching distribution",
      }),
    ];
    renderSlot();

    const latestBuild = screen.getByTestId("environment-latest-build");
    expect(within(latestBuild).getByText(message)).toBeInTheDocument();
    const note = within(latestBuild).getByTestId("environment-previous-image-note");
    expect(note).toHaveTextContent("The previous image is still in use.");
    expect(note).toHaveTextContent("New sessions start on the last successful build");
    // The log link sits in the same block.
    expect(
      await within(latestBuild).findByRole("button", { name: "Show log" })
    ).toBeInTheDocument();
    await user.click(within(latestBuild).getByRole("button", { name: "Show log" }));
    expect(screen.getByTestId("environment-build-log")).toHaveTextContent(
      "No matching distribution"
    );
  });

  it("shows the note while a newer build is still running, and not otherwise", () => {
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "running" }),
      using_previous_build: true,
    });
    server.buildReads.b1 = [buildDetail({ status: "running" })];
    const first = renderSlot();
    expect(screen.getByTestId("environment-previous-image-note")).toBeInTheDocument();
    first.unmount();

    server.env = environment({
      image_status: "failed",
      latest_build: build({ status: "failed", error: "apt-get exited 100" }),
      using_previous_build: false,
    });
    server.buildReads.b1 = [buildDetail({ status: "failed", error: "apt-get exited 100" })];
    renderSlot();
    expect(screen.queryByTestId("environment-previous-image-note")).toBeNull();
  });

  it("shows the versions the last build installed", () => {
    server.env = environment({
      python_enabled: true,
      node_enabled: true,
      pip_packages: ["pandas"],
      npm_packages: ["lodash"],
      image_status: "ready",
      latest_build: build({ status: "succeeded" }),
      installed: {
        pip: [
          { name: "numpy", version: "2.0.1" },
          { name: "pandas", version: "2.2.3" },
        ],
        npm: [{ name: "lodash", version: "4.17.21" }],
      },
    });
    server.buildReads.b1 = [buildDetail({ status: "succeeded", log_tail: "ok" })];
    renderSlot();

    const block = screen.getByTestId("environment-installed-packages");
    expect(within(block).getByText("pandas 2.2.3")).toBeInTheDocument();
    expect(within(block).getByText("numpy 2.0.1")).toBeInTheDocument();
    expect(within(block).getByText("lodash 4.17.21")).toBeInTheDocument();
  });

  it("lists the latest build's pinned files with their sizes", async () => {
    server.env = environment({
      image_status: "ready",
      latest_build: build({ status: "succeeded" }),
    });
    server.buildReads.b1 = [
      buildDetail({
        status: "succeeded",
        log_tail: "ok",
        files: [
          {
            url: "https://download.blender.org/release/blender-5.2.3.tar.xz",
            sha256: "a".repeat(64),
            path: "/opt/blender",
            unpack: true,
            strip_components: 1,
            size: 345_000_000,
          },
        ],
      }),
    ];
    renderSlot();

    const block = await screen.findByTestId("environment-build-files");
    expect(within(block).getByText("Files (1)")).toBeInTheDocument();
    expect(within(block).getByText("blender-5.2.3.tar.xz")).toBeInTheDocument();
    expect(within(block).getByText("329 MiB")).toBeInTheDocument();
    expect(within(block).getByText("/opt/blender")).toBeInTheDocument();
  });

  it("builds: POST, poll while queued and running, then stop and re-read on success", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.onPostBuild = () => {
      server.env = environment({
        image_status: "building",
        latest_build: build({ status: "queued", finished_at: null, started_at: null }),
      });
      return jsonResponse(
        buildDetail({ status: "queued", started_at: null, finished_at: null }),
        202
      );
    };
    server.buildReads.b1 = [
      buildDetail({ status: "running", finished_at: null }),
      buildDetail({ status: "succeeded", log_tail: "Successfully built" }),
    ];
    renderSlot();
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("No image");
    expect(within(slot()).getByText("Nothing has been built or tested yet.")).toBeInTheDocument();

    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    const queued = await within(slot()).findByRole("button", { name: "Build queued…" });
    expect(queued).toBeDisabled();
    expect(queued).toHaveAttribute("aria-busy", "true");
    expect(calls("POST", `${BASE}/build`)).toBe(1);
    expect(announcer()).toHaveTextContent("Build queued.");
    await waitFor(() =>
      expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
        "Image building"
      )
    );
    expect(screen.getByText("The log appears when the build finishes.")).toBeInTheDocument();
    // The test button is independent of the build.
    expect(within(slot()).getByRole("button", { name: "Test" })).toBeEnabled();

    // Server state for the re-read after the build finishes.
    server.env = environment({ image_status: "ready", latest_build: build() });
    server.builds = [build()];

    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Building…" })).toBeDisabled();
    expect(announcer()).toHaveTextContent("Build running.");

    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("Build succeeded.");
    await waitFor(() =>
      expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("Image ready")
    );
    expect(screen.getByTestId("environment-latest-build")).toHaveTextContent("Succeeded");
    expect(screen.getByRole("button", { name: "Show log" })).toBeInTheDocument();

    // Terminal: no more reads of the job, however long we wait.
    const reads = calls("GET", `${BASE}/builds/b1`);
    expect(reads).toBe(2);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * 10);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(reads);
    expect(announcer()).toHaveTextContent("Build succeeded.");
  });

  it("tests: POST, poll, then show the checks and the new test badge", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.env = environment({ image_status: "ready", latest_build: build() });
    server.buildReads.b1 = [buildDetail()];
    server.onPostTest = () =>
      jsonResponse(
        testRun({ status: "queued", started_at: null, finished_at: null, results: [] }),
        202
      );
    server.testReads.t1 = [
      { ...testRun({ status: "running", finished_at: null }), results: [] },
      { ...testRun({ status: "failed", error: "1 check failed" }), results: CHECKS },
    ];
    renderSlot();

    await user.click(within(slot()).getByRole("button", { name: "Test" }));
    expect(await within(slot()).findByRole("button", { name: "Test queued…" })).toBeDisabled();
    expect(announcer("test")).toHaveTextContent("Test queued.");

    server.env = environment({
      image_status: "ready",
      latest_build: build(),
      test_status: "failed",
      latest_test: testRun({ status: "failed", error: "1 check failed" }),
    });
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Testing…" })).toBeDisabled();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);

    expect(within(slot()).getByRole("button", { name: "Test" })).toBeEnabled();
    expect(announcer("test")).toHaveTextContent("Test failed: 1 check failed");
    await waitFor(() =>
      expect(within(slot()).getByTestId("environment-test-badge")).toHaveTextContent("Tests failed")
    );
    const checks = screen.getByRole("table", { name: "Test checks" });
    expect(within(checks).getAllByRole("row")).toHaveLength(6);
    expect(screen.getByTestId("environment-latest-test")).toHaveTextContent("1 check failed");
  });

  it("polls a job already running when the page opens, without a click", async () => {
    const running = build({ status: "running", finished_at: null });
    server.env = environment({ image_status: "building", latest_build: running });
    server.buildReads.b1 = [
      buildDetail({ status: "running", finished_at: null }),
      buildDetail({ status: "running", finished_at: null }),
      buildDetail({ status: "failed", error: "Superseded" }),
    ];
    renderSlot();
    expect(within(slot()).getByRole("button", { name: "Building…" })).toBeDisabled();

    await advance(0);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("Build failed: Superseded");
  });

  it("stops polling on unmount", async () => {
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "queued", started_at: null, finished_at: null }),
    });
    server.buildReads.b1 = [buildDetail({ status: "queued", started_at: null, finished_at: null })];
    const { unmount } = renderSlot();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * 2);
    const reads = calls("GET", `${BASE}/builds/b1`);
    expect(reads).toBeGreaterThanOrEqual(2);

    unmount();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * 10);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(reads);
  });

  it("stops polling after the cap, says so, and resumes on 'Check again'", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "running", finished_at: null }),
    });
    server.buildReads.b1 = [buildDetail({ status: "running", finished_at: null })];
    renderSlot();
    await advance(0);
    const detailReads = calls("GET", `${BASE}/builds/b1`); // the page-open detail read

    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(detailReads + ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS);
    const stopped = screen.getByTestId("environment-build-poll-stopped");
    expect(stopped).toHaveTextContent(
      "Stopped checking the build after 40 minutes; it may still be running."
    );

    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * 10);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(detailReads + ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS);

    server.buildReads.b1 = [buildDetail({ status: "succeeded" })];
    await user.click(within(stopped).getByRole("button", { name: "Check again" }));
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(screen.queryByTestId("environment-build-poll-stopped")).toBeNull();
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("Build succeeded.");
  });

  it("shows a refused start inline and re-enables the button", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.onPostBuild = () => jsonResponse({ detail: "Execution environment not found" }, 404);
    renderSlot();
    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    expect(await within(slot()).findByRole("alert")).toHaveTextContent(
      "Execution environment not found"
    );
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("");
  });

  it("shows the last 10 builds and tests with outcome and duration", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.builds = Array.from({ length: 12 }, (_, i) =>
      build({
        id: `b${i}`,
        status: i === 0 ? "failed" : "succeeded",
        error: i === 0 ? "boom" : null,
      })
    );
    server.tests = [
      testRun({ id: "t0", status: "running", finished_at: null }),
      testRun({ id: "t1", status: "passed" }),
    ];
    renderSlot();

    const toggle = await within(slot()).findByRole("button", {
      name: "Show history (10 builds, 2 tests)",
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);

    const builds = screen.getByRole("table", { name: "Build history" });
    const buildRows = within(builds).getAllByRole("row").slice(1);
    expect(buildRows).toHaveLength(10);
    expect(buildRows[0]).toHaveTextContent("Failed");
    expect(buildRows[0]).toHaveTextContent("1m 5s");
    expect(buildRows[0]).toHaveTextContent("boom");
    expect(buildRows[1]).toHaveTextContent("Succeeded");

    const tests = screen.getByRole("table", { name: "Test history" });
    const testRows = within(tests).getAllByRole("row").slice(1);
    expect(testRows).toHaveLength(2);
    expect(testRows[0]).toHaveTextContent("Running");
    expect(testRows[0]).toHaveTextContent("—");
    expect(testRows[1]).toHaveTextContent("Passed");
    expect(testRows[1]).toHaveTextContent("30s");
    expect(
      within(slot()).getByRole("button", { name: "Hide history (10 builds, 2 tests)" })
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("adopts the environment a save hands in, and polls the build it queued", async () => {
    const { rerenderWith } = renderSlot(
      environment({ image_status: "ready", latest_build: build() })
    );
    server.buildReads.b1 = [buildDetail()];
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("Image ready");

    const queued = build({
      id: "b2",
      status: "queued",
      created_at: "2026-10-13T11:00:00Z",
      started_at: null,
      finished_at: null,
    });
    server.buildReads.b2 = [
      buildDetail({
        id: "b2",
        status: "queued",
        created_at: "2026-10-13T11:00:00Z",
        started_at: null,
        finished_at: null,
      }),
      buildDetail({ id: "b2", status: "succeeded", created_at: "2026-10-13T11:00:00Z" }),
    ];
    rerenderWith(environment({ image_status: "building", latest_build: queued }));
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image building"
    );
    expect(within(slot()).getByRole("button", { name: "Build queued…" })).toBeDisabled();
    // Adopting the job the save queued is not a change the card announces;
    // its detail read (still queued) says nothing either.
    await advance(0);
    expect(calls("GET", `${BASE}/builds/b2`)).toBe(1);
    expect(announcer()).toHaveTextContent("");

    server.env = environment({ image_status: "ready", latest_build: build({ id: "b2" }) });
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("Build succeeded.");
  });

  it("backs off after consecutive failed reads, then recovers and clears the error", async () => {
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "running", finished_at: null }),
    });
    const running = buildDetail({ status: "running", finished_at: null });
    // The page-open detail read, three failed polls, then good ones.
    server.buildReads.b1 = [running, failing(500), failing(500), failing(500), running];
    renderSlot();
    await advance(0);
    const reads = () => calls("GET", `${BASE}/builds/b1`);
    expect(reads()).toBe(1);

    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS); // t=2s: fails
    expect(reads()).toBe(2);
    expect(within(slot()).getByText("Couldn't check the build: boom")).toBeInTheDocument();
    // Fake time also drifts with real time (shouldAdvanceTime), so each
    // check stops a second short of the next read rather than 1 ms short.
    await advance(jobPollDelay(1) - 1000); // the next waits 4 s, not 2
    expect(reads()).toBe(2);
    await advance(1000); // t=6s: fails
    expect(reads()).toBe(3);
    await advance(jobPollDelay(2) - 1000); // then 8 s
    expect(reads()).toBe(3);
    await advance(1000); // t=14s: fails
    expect(reads()).toBe(4);
    await advance(jobPollDelay(3)); // then 16 s: t=30s, a good read
    expect(reads()).toBe(5);
    expect(within(slot()).queryByText(/Couldn't check the build/)).toBeNull();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS); // back to every 2 s
    expect(reads()).toBe(6);
    expect(within(slot()).getByRole("button", { name: "Building…" })).toBeDisabled();
  });

  it("stops at once on a 404, says the job is gone, and frees the button", async () => {
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "running", finished_at: null }),
    });
    server.buildReads.b1 = [buildDetail({ status: "running", finished_at: null }), failing(404)];
    renderSlot();
    await advance(0);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(
      within(slot()).getByText("This environment or job no longer exists.")
    ).toBeInTheDocument();
    const reads = calls("GET", `${BASE}/builds/b1`);
    expect(reads).toBe(2);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS * 20);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(reads);
    expect(screen.queryByTestId("environment-build-poll-stopped")).toBeNull();
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    // The job's last-known "Running" no longer stands beside "no longer exists".
    const latest = screen.getByTestId("environment-latest-build");
    expect(latest).toHaveTextContent("Gone");
    expect(latest).not.toHaveTextContent("Running");
  });

  it("drops a job's read error when a new job replaces it", async () => {
    const { rerenderWith } = renderSlot(
      environment({
        image_status: "building",
        latest_build: build({ status: "running", finished_at: null }),
      })
    );
    server.buildReads.b1 = [buildDetail({ status: "running", finished_at: null }), failing(500)];
    await advance(0);
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByText("Couldn't check the build: boom")).toBeInTheDocument();

    const newer = {
      id: "b2",
      created_at: "2026-10-13T11:00:00Z",
      started_at: null,
      finished_at: null,
    };
    server.buildReads.b2 = [buildDetail({ ...newer, status: "queued" })];
    rerenderWith(
      environment({ image_status: "building", latest_build: build({ ...newer, status: "queued" }) })
    );
    expect(within(slot()).queryByText(/Couldn't check the build/)).toBeNull();
    expect(within(slot()).getByRole("button", { name: "Build queued…" })).toBeDisabled();
  });

  it("keeps a build and a test announcement apart, and says a repeated message again", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.onPostBuild = () =>
      jsonResponse(buildDetail({ status: "queued", started_at: null, finished_at: null }), 202);
    server.onPostTest = () =>
      jsonResponse(testRun({ status: "queued", started_at: null, finished_at: null }), 202);
    server.buildReads.b1 = [buildDetail({ status: "failed", error: "boom" })];
    server.testReads.t1 = [{ ...testRun({ status: "passed" }), results: CHECKS }];
    renderSlot();

    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    await user.click(within(slot()).getByRole("button", { name: "Test" }));
    await waitFor(() => expect(announcer("test")).toHaveTextContent("Test queued."));
    expect(announcer("build")).toHaveTextContent("Build queued.");

    // Both finish within the same poll: neither message overwrites the other.
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(announcer("build")).toHaveTextContent("Build failed: boom");
    expect(announcer("test")).toHaveTextContent("Test passed.");
    const first = announcer("build").firstElementChild;

    // A second build that fails the same way: the message is a new node, so
    // a screen reader says it again even though the text is unchanged.
    server.onPostBuild = () =>
      jsonResponse(
        buildDetail({
          id: "b2",
          status: "queued",
          created_at: "2026-10-13T11:00:00Z",
          started_at: null,
          finished_at: null,
        }),
        202
      );
    server.buildReads.b2 = [
      buildDetail({
        id: "b2",
        status: "failed",
        error: "boom",
        created_at: "2026-10-13T11:00:00Z",
      }),
    ];
    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    await waitFor(() => expect(announcer("build")).toHaveTextContent("Build queued."));
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(announcer("build")).toHaveTextContent("Build failed: boom");
    expect(announcer("build").firstElementChild).not.toBe(first);
    expect(announcer("build").children).toHaveLength(1);
  });

  it("never rewinds a finished job with a slower, older read of it", async () => {
    server.env = environment({
      image_status: "building",
      latest_build: build({ status: "running", finished_at: null }),
    });
    // The page-open detail read is held; the first poll finds the end.
    const slow = deferred();
    let held = false;
    server.intercept = (method, path) => {
      if (method === "GET" && path === `${BASE}/builds/b1` && !held) {
        held = true;
        return slow.promise;
      }
      return undefined;
    };
    server.buildReads.b1 = [buildDetail({ status: "succeeded", log_tail: "done" })];
    renderSlot();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(announcer()).toHaveTextContent("Build succeeded.");

    await act(async () => {
      slow.resolve(jsonResponse(buildDetail({ status: "running", finished_at: null })));
    });
    await advance(0);
    expect(within(slot()).getByRole("button", { name: "Build" })).toBeEnabled();
    expect(screen.getByTestId("environment-latest-build")).toHaveAttribute(
      "data-status",
      "succeeded"
    );
    expect(announcer()).toHaveTextContent("Build succeeded.");
  });

  it("never replaces a newer job with an older one that answers late", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const post = deferred();
    server.intercept = (method, path) =>
      method === "POST" && path === `${BASE}/build` ? post.promise : undefined;
    const { rerenderWith } = renderSlot();
    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    expect(within(slot()).getByRole("button", { name: "Starting build…" })).toBeDisabled();

    // A save hands in a newer build while the POST is still out.
    const newer = {
      id: "b2",
      created_at: "2026-10-13T11:00:00Z",
      started_at: null,
      finished_at: null,
    };
    server.buildReads.b2 = [buildDetail({ ...newer, status: "queued" })];
    rerenderWith(
      environment({ image_status: "building", latest_build: build({ ...newer, status: "queued" }) })
    );
    await advance(0);

    // The POST answers with an older job (created before the save's).
    await act(async () => {
      post.resolve(jsonResponse(buildDetail({ status: "running", finished_at: null }), 202));
    });
    await advance(0);
    const latest = screen.getByTestId("environment-latest-build");
    expect(latest).toHaveAttribute("data-status", "queued");
    expect(within(slot()).getByRole("button", { name: "Build queued…" })).toBeDisabled();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(calls("GET", `${BASE}/builds/b1`)).toBe(0);
    expect(calls("GET", `${BASE}/builds/b2`)).toBeGreaterThanOrEqual(2);
  });

  it("while a test runs, shows and polls the image build it starts itself", async () => {
    server.env = environment({
      image_status: "stale",
      test_status: "stale",
      latest_test: testRun({ status: "running", finished_at: null }),
    });
    server.testReads.t1 = [{ ...testRun({ status: "running", finished_at: null }), results: [] }];
    renderSlot();
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image out of date"
    );

    // The test needed an image and queued a build of it.
    const queued = { id: "b9", status: "queued", started_at: null, finished_at: null };
    server.env = environment({
      image_status: "building",
      latest_build: build(queued),
      test_status: "stale",
      latest_test: testRun({ status: "running", finished_at: null }),
    });
    server.buildReads.b9 = [buildDetail(queued)];
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image building"
    );
    expect(within(slot()).getByRole("button", { name: "Build queued…" })).toBeDisabled();
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(calls("GET", `${BASE}/builds/b9`)).toBeGreaterThanOrEqual(2);
  });

  it("drops an environment read that a later one overtook", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    server.onPostBuild = () =>
      jsonResponse(buildDetail({ status: "queued", started_at: null, finished_at: null }), 202);
    server.buildReads.b1 = [buildDetail({ status: "succeeded" })];
    // The first environment read (after the POST) is slow and says "building";
    // the one after the build finished says "ready" and lands first.
    const slow = deferred();
    let envReads = 0;
    server.intercept = (method, path) => {
      if (method !== "GET" || path !== BASE) return undefined;
      envReads += 1;
      return envReads === 1 ? slow.promise : undefined;
    };
    renderSlot();
    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    await within(slot()).findByRole("button", { name: "Build queued…" });
    server.env = environment({ image_status: "ready", latest_build: build() });
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    await waitFor(() =>
      expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("Image ready")
    );
    await act(async () => {
      slow.resolve(
        jsonResponse(
          environment({
            image_status: "building",
            latest_build: build({ status: "queued", started_at: null, finished_at: null }),
          })
        )
      );
    });
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("Image ready");
  });

  it("renders statuses and checks it does not know as their raw values", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const odd = testRun({ status: "cancelled" });
    server.env = environment({
      image_status: "pruned",
      test_status: "flaky",
      latest_test: odd,
    });
    server.testReads.t1 = [{ ...odd, results: [{ check: "network", name: "dns", ok: true }] }];
    server.tests = [odd];
    renderSlot();
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent("pruned");
    expect(within(slot()).getByTestId("environment-test-badge")).toHaveTextContent("flaky");
    expect(screen.getByTestId("environment-latest-test")).toHaveTextContent("cancelled");
    expect(screen.getByRole("table", { name: "Test checks" })).toHaveTextContent("network");
    await user.click(within(slot()).getByRole("button", { name: /^Show history/ }));
    expect(screen.getByRole("table", { name: "Test history" })).toHaveTextContent("cancelled");
  });

  it("keeps at most one test-driven environment read in flight", async () => {
    server.env = environment({
      test_status: "untested",
      latest_test: testRun({ status: "running", finished_at: null }),
    });
    server.testReads.t1 = [{ ...testRun({ status: "running", finished_at: null }), results: [] }];
    // Every environment read hangs.
    const hung = deferred();
    server.intercept = (method, path) =>
      method === "GET" && path === BASE ? hung.promise : undefined;
    renderSlot();
    await advance(0);
    for (let i = 0; i < 10; i += 1) await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(calls("GET", `${BASE}/tests/t1`)).toBeGreaterThanOrEqual(10);
    expect(calls("GET", BASE)).toBe(1);

    // Once it answers, the next tick may read again.
    await act(async () => {
      hung.resolve(jsonResponse(server.env));
    });
    server.intercept = undefined;
    await advance(ENVIRONMENT_JOB_POLL_INTERVAL_MS);
    expect(calls("GET", BASE)).toBe(2);
  });

  it("lets a save supersede an environment read already in flight", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const queued = { status: "queued", started_at: null, finished_at: null };
    server.onPostBuild = () => jsonResponse(buildDetail(queued), 202);
    server.buildReads.b1 = [buildDetail(queued)];
    // The read the POST starts is slow and will say "building".
    const slow = deferred();
    server.intercept = (method, path) =>
      method === "GET" && path === BASE ? slow.promise : undefined;
    const { rerenderWith } = renderSlot();
    await user.click(within(slot()).getByRole("button", { name: "Build" }));
    await within(slot()).findByRole("button", { name: "Build queued…" });
    expect(calls("GET", BASE)).toBe(1);

    // A save lands first: the page's environment says the image is out of date.
    rerenderWith(environment({ image_status: "stale", latest_build: build(queued) }));
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image out of date"
    );

    await act(async () => {
      slow.resolve(
        jsonResponse(environment({ image_status: "building", latest_build: build(queued) }))
      );
    });
    await advance(0);
    expect(within(slot()).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image out of date"
    );
  });
});
