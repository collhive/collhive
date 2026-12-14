/**
 * Sociable tests for the Status tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceStatusTab / ServiceImageStatus /
 * ServiceContainersSection / StopServiceContainerModal (ConfirmModal) ->
 * usePolledRead -> useClient (real) -> fetch (seam). External seams mocked:
 * fetch, next/navigation, time (vitest fake timers).
 *
 * Behaviour verified:
 *   1. The image: its state, the latest build (a failed one's error and log
 *      tail), the installed packages; Build image and Extract tools again
 *      each queue one job and re-read the service.
 *   2. Missing secrets are named, with a way to the Secrets tab.
 *   3. This service's containers: version, published or not, times; Stop is a
 *      plain confirm that posts the stop; the list is re-read every 10 s only
 *      while the tab is open.
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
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
const CONTAINERS = `${BASE}/containers`;

function container(over: Record<string, unknown> = {}) {
  const now = Date.now();
  return {
    id: "c1",
    service: { id: "svc-1", display_name: "Customer lookup" },
    revision_id: "rev-1",
    image_hash: "img",
    source_hash: "src",
    status: "running",
    published_revision: true,
    revision_number: 1,
    started_at: new Date(now - 40 * 60_000).toISOString(),
    last_used_at: new Date(now - 2 * 60_000).toISOString(),
    idle_timeout_seconds: 900,
    max_lifetime_seconds: 7200,
    idle_expires_at: new Date(now + 13 * 60_000).toISOString(),
    lifetime_expires_at: new Date(now + 80 * 60_000).toISOString(),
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

const containerReads = () => calls(fetchStub, "GET", CONTAINERS).length;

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

describe("Status tab: image and versions", () => {
  const FAILED_BUILD = {
    id: "b1",
    service_id: "svc-1",
    image_hash: "img",
    status: "failed",
    error: "apt-get failed: unable to locate package nosuchpkg",
    requested_by: null,
    created_at: "2026-10-30T10:00:00Z",
    started_at: null,
    finished_at: "2026-10-30T10:01:00Z",
  };

  it("shows the image state, a failed build's error and log, and the installed packages", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          image_status: "failed",
          latest_build: FAILED_BUILD,
          installed: { pip: [{ name: "requests", version: "2.32.3" }], npm: [] },
        }),
      [`GET ${SVC}/builds/b1`]: () => ({
        ...FAILED_BUILD,
        base_image: "debian:trixie-slim",
        packages: ["nosuchpkg"],
        image: "collhive-env/svc-1:img",
        log_tail: "E: Unable to locate package nosuchpkg",
      }),
      [`GET ${CONTAINERS}`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    const image = await screen.findByTestId("service-image-status");
    expect(within(image).getByText("Build failed")).toBeInTheDocument();
    expect(await within(image).findByTestId("service-build-error")).toHaveTextContent(
      "apt-get failed: unable to locate package nosuchpkg"
    );
    await user.click(await within(image).findByRole("button", { name: "Show log" }));
    expect(screen.getByTestId("environment-build-log")).toHaveTextContent(
      "E: Unable to locate package nosuchpkg"
    );
    expect(screen.getByTestId("environment-installed-packages")).toHaveTextContent(
      "requests 2.32.3"
    );
  });

  it("Build image queues a build and re-reads the service", async () => {
    let reads = 0;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => {
        reads += 1;
        return service();
      },
      [`POST ${SVC}/build`]: () => jsonOk(),
      [`GET ${CONTAINERS}`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Build image" }));
    await waitFor(() => expect(calls(fetchStub, "POST", `${SVC}/build`)).toHaveLength(1));
    await waitFor(() => expect(reads).toBeGreaterThan(1));
  });

  it("Extract tools again queues one extraction", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`POST ${SVC}/revisions`]: () => revision({ id: "rev-3", number: 3, status: "queued" }),
      [`GET ${CONTAINERS}`]: () => [],
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Extract tools again" }));
    await waitFor(() => expect(calls(fetchStub, "POST", `${SVC}/revisions`)).toHaveLength(1));
  });

  it("names the missing secrets and leads to the Secrets tab", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ missing_secrets: ["API_KEY", "REGION"] }),
      [`GET ${CONTAINERS}`]: () => [],
      [`GET ${SVC}/secrets`]: () => ({
        secrets: [],
        referenced: ["API_KEY", "REGION"],
        missing: [],
      }),
    });
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByTestId("service-missing-secrets")).toHaveTextContent(
      "Missing secrets: API_KEY, REGION."
    );
    await user.click(screen.getByRole("button", { name: "Set them on the Secrets tab" }));
    expect(nav.get().get("tab")).toBe("secrets");
  });
});

function jsonOk() {
  return {
    id: "b2",
    service_id: "svc-1",
    image_hash: "img",
    status: "queued",
    created_at: "2026-10-30T10:00:00Z",
    base_image: "debian:trixie-slim",
    packages: [],
    image: "x",
  };
}

describe("Status tab: containers", () => {
  it("lists this service's containers and stops one through a plain confirm", async () => {
    let live = [container()];
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${CONTAINERS}`]: () => live,
      [`POST ${CONTAINERS}/c1/stop`]: () => {
        live = [];
        return { id: "c1", service_id: "svc-1", stopped: true };
      },
    });
    const user = userEvent.setup();
    renderPage();
    const table = await screen.findByRole("table", { name: "Containers" });
    // The table is there from the first render, holding a "Loading…" row until
    // the containers arrive: wait for the container's own row, not a row count.
    const row = await within(table).findByRole("row", { name: /Published/ });
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(row).toHaveTextContent("v1");
    expect(row).toHaveTextContent("Published");
    expect(row).toHaveTextContent("Running");
    expect(row).toHaveTextContent("in 13 minutes");
    expect(
      fetchStub.mock.calls.some(([u]) => (u as string).endsWith("/containers?service_id=svc-1"))
    ).toBe(true);

    await user.click(
      within(row).getByRole("button", { name: "Stop the container of Customer lookup, version 1" })
    );
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Stop this container? A call running in it is lost; the next call starts a new one."
    );
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(calls(fetchStub, "POST", `${CONTAINERS}/c1/stop`)).toHaveLength(1));
    expect(await screen.findByText("No containers are running.")).toBeInTheDocument();
  });

  it("re-reads every 10 seconds only while the Status tab is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${CONTAINERS}`]: () => [],
      [`GET ${SVC}/secrets`]: () => ({ secrets: [], referenced: [], missing: [] }),
    });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    renderPage();
    await screen.findByText("No containers are running.");
    expect(containerReads()).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_100);
    });
    expect(containerReads()).toBe(2);

    await user.click(screen.getByRole("tab", { name: "Secrets" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_000);
    });
    expect(containerReads()).toBe(2);
  });
});
