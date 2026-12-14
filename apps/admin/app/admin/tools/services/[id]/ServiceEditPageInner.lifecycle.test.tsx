/**
 * Sociable tests for the process lifecycle on `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceSettingsTab / ServiceLifecycleCard (SegmentedControl,
 * Input) and ServiceStatusTab / ServiceSessionsSection / EndServiceSessionModal (ConfirmModal) ->
 * usePolledRead -> useClient (real) -> fetch (seam). External seams mocked: fetch,
 * next/navigation.
 *
 * Behaviour verified:
 *   1. An existing MCP server offers "Fresh process per call" and "Keep a process per employee"
 *      with the three limits of a kept process and their helpers; the PATCH carries only what
 *      changed; the ranges, idle within lifetime and the memory limit on the count are checked
 *      before a request; a 422 lands under its own field.
 *   2. A code service shows the fixed choice and why, with no control and no limits.
 *   3. The Status tab lists the kept processes (employee, version, times, calls, never a
 *      credential) and End is a plain confirm that deletes that one and re-reads the list;
 *      nothing is listed for a per-call service.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import {
  BASE,
  calls,
  installReplaceState,
  jsonResponse,
  mcpService,
  nav,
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
const SESSIONS = `${SVC}/sessions`;

function renderPage(tab: string) {
  localStorage.setItem("collhive_token", "test-token");
  nav.set(`tab=${tab}`);
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

function session(over: Record<string, unknown> = {}) {
  const now = Date.now();
  return {
    id: "k".repeat(64),
    container_id: "c1",
    user: { id: "u1", display_name: "Ann Lee", email: "ann@example.com" },
    revision_id: "rev-1",
    revision_number: 1,
    started_at: new Date(now - 30 * 60_000).toISOString(),
    last_used_at: new Date(now - 2 * 60_000).toISOString(),
    busy: false,
    requests: 7,
    ...over,
  };
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("Settings tab: the process lifecycle", () => {
  it("offers both choices to an MCP server and sends only what changed", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: ({ body }) =>
        mcpService({
          lifecycle: body.lifecycle,
          session_idle_seconds: body.session_idle_seconds ?? 600,
        }),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const group = await screen.findByRole("radiogroup", { name: "Process lifecycle" });
    expect(within(group).getByRole("radio", { name: "Keep a process per employee" })).toBeChecked();
    expect(within(group).getByRole("radio", { name: "Fresh process per call" })).not.toBeChecked();
    expect(screen.getByText(/never between employees/)).toBeInTheDocument();
    expect(screen.getByLabelText("Kept process idle time (seconds)")).toHaveValue("600");
    expect(screen.getByLabelText("Kept process lifetime (seconds)")).toHaveValue("3600");
    expect(screen.getByLabelText("Kept processes")).toHaveValue("5");
    expect(screen.getByText(/60 to 86400\. A kept process ends when its employee/)).toBeVisible();

    await user.click(within(group).getByRole("radio", { name: "Fresh process per call" }));
    expect(screen.getByText(/Nothing is remembered between calls\./)).toBeInTheDocument();
    const idle = screen.getByLabelText("Kept process idle time (seconds)");
    await user.clear(idle);
    await user.type(idle, "120");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByTestId("service-tab-note")).toHaveTextContent("Saved.");
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      lifecycle: "per_call",
      session_idle_seconds: 120,
    });
  });

  it("checks the limits of a kept process before asking the server", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => mcpService() });
    const user = userEvent.setup();
    renderPage("settings");
    const idle = await screen.findByLabelText("Kept process idle time (seconds)");
    await user.clear(idle);
    await user.type(idle, "30");
    const lifetime = screen.getByLabelText("Kept process lifetime (seconds)");
    await user.clear(lifetime);
    await user.type(lifetime, "400");
    const warm = screen.getByLabelText("Kept processes");
    await user.clear(warm);
    await user.type(warm, "6");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText(
        "The idle time of a kept process (seconds) must be a whole number from 60 to 86400."
      )
    ).toBeInTheDocument();
    expect(screen.getByText(/2048 MiB carry at most 5 kept processes/)).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);

    await user.clear(idle);
    await user.type(idle, "500");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText(
        "The idle time of a kept process must not be longer than its lifetime."
      )
    ).toBeInTheDocument();
  });

  it("puts a server refusal under its own field", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`PATCH ${SVC}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "max_warm_sessions_too_high",
              field: "max_warm_sessions",
              message: "5 kept processes with 2048 MiB give each less than the floor.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage("settings");
    const warm = await screen.findByLabelText("Kept processes");
    await user.clear(warm);
    await user.type(warm, "4");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText("5 kept processes with 2048 MiB give each less than the floor.")
    ).toBeInTheDocument();
  });

  it("shows a code service its fixed choice and why, with no control", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service() });
    renderPage("settings");
    const fixed = await screen.findByTestId("service-lifecycle-fixed");
    expect(fixed).toHaveTextContent("Fresh process per call");
    expect(fixed).toHaveTextContent("Only an existing MCP server (stdio)");
    expect(screen.queryByRole("radiogroup", { name: "Process lifecycle" })).toBeNull();
    expect(screen.queryByLabelText("Kept processes")).toBeNull();
  });
});

describe("Status tab: the kept processes", () => {
  it("lists them by employee and version and ends one after a confirm", async () => {
    let listed = [session(), session({ id: "j".repeat(64), requests: 1, busy: true, user: null })];
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => mcpService(),
      [`GET ${BASE}/containers`]: () => [],
      [`GET ${SESSIONS}`]: () => listed,
      [`DELETE ${SESSIONS}/${"k".repeat(64)}`]: () => {
        listed = listed.slice(1);
        return { ended: true };
      },
    });
    const user = userEvent.setup();
    renderPage("status");
    const section = await screen.findByTestId("service-sessions");
    expect(await within(section).findByText("Ann Lee")).toBeInTheDocument();
    expect(within(section).getByText("ann@example.com")).toBeInTheDocument();
    expect(within(section).getAllByText("v1")).toHaveLength(2);
    expect(within(section).getByText("Running now")).toBeInTheDocument();
    expect(within(section).getByText("7")).toBeInTheDocument();
    // The columns are the employee, the version, the times and the calls: nothing else.
    expect(
      within(section)
        .getAllByRole("columnheader")
        .map((h) => h.textContent)
    ).toEqual(["Employee", "Email", "Version", "Started", "Last used", "Calls", ""]);

    await user.click(
      within(section).getByRole("button", { name: "End the process of Ann Lee (ann@example.com)" })
    );
    expect(
      screen.getByText(/End this employee's process\? A call running in it finishes first/)
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "End" }));
    await waitFor(() => expect(calls(fetchStub, "DELETE")).toHaveLength(1));
    expect(calls(fetchStub, "DELETE")[0].path).toBe(`${SESSIONS}/${"k".repeat(64)}`);
    // The list is read again: the process that was ended is gone from it.
    await waitFor(() => expect(within(section).queryByText("Ann Lee")).toBeNull());
  });

  it("shows nothing for a service that starts a fresh process per call", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service(),
      [`GET ${BASE}/containers`]: () => [],
      [`GET ${SESSIONS}`]: () => [],
    });
    renderPage("status");
    await screen.findByTestId("service-containers");
    expect(screen.queryByTestId("service-sessions")).toBeNull();
  });
});
