/**
 * Sociable tests for the Live view card of the Settings tab of `/admin/tools/services/[id]`.
 *
 * Cluster: ServiceEditPageInner -> ServiceSettingsTab -> ServiceLiveViewCard /
 * ServiceLiveViewToolRow -> useClient (real) -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Each tool of a code service has a switch; the card is absent for a stdio MCP service.
 *   2. Switching a tool on away from the definition saves the choice at once; switching it back
 *      to what the definition says clears the choice (null).
 *   3. A refusal puts the switch back and shows the server's text.
 *   4. A service with daemons cannot switch a tool on until the daemon statement is saved; the
 *      statement is saved with the settings.
 *   5. The rate and picture size are range-checked before a request and saved with the settings.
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
  nav,
  routeFetch,
  service,
  tool,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1", routerPush);
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;
const SETTING = `${SVC}/tool-settings/greet`;
const DAEMON = { name: "chrome", command: ["chrome"] };

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=settings");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

function streamingTool(over: Record<string, unknown> = {}) {
  return tool({
    streams: false,
    streams_by_definition: false,
    live_view_override: null,
    ...over,
  });
}

function settingResponse(liveView: boolean | null) {
  return {
    tool_name: "greet",
    enabled: true,
    read_only: null,
    destructive: null,
    description: null,
    live_view: liveView,
    updated_at: "2026-12-25T00:00:00Z",
    updated_by: null,
  };
}

beforeAll(() => installReplaceState());
beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("Live view card", () => {
  it("lists each tool with its switch, and is absent for a stdio MCP service", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ tools: [streamingTool()] }) });
    const { unmount } = renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    expect(within(row).getByRole("switch", { name: "greet" })).toHaveAttribute(
      "aria-checked",
      "false"
    );
    expect(row).toHaveTextContent("Off unless you switch it on.");
    unmount();
    fetchStub.mockReset();
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ runtime: "stdio_mcp", tools: [streamingTool()] }),
    });
    renderPage();
    await screen.findByLabelText("Name");
    expect(screen.queryByTestId("service-live-view")).not.toBeInTheDocument();
  });

  it("says a tool is on because the definition says so", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ tools: [streamingTool({ streams: true, streams_by_definition: true })] }),
    });
    renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    expect(row).toHaveTextContent("On because the definition says so.");
    expect(within(row).getByRole("switch")).toHaveAttribute("aria-checked", "true");
  });

  it("saves a switch at once, and clears the choice when it goes back to the definition", async () => {
    let stored = streamingTool();
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [stored] }),
      [`PUT ${SETTING}`]: ({ body }) => {
        stored = streamingTool({
          streams: body.live_view ?? false,
          live_view_override: body.live_view,
        });
        return settingResponse(body.live_view);
      },
    });
    const user = userEvent.setup();
    renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    await user.click(within(row).getByRole("switch"));
    await waitFor(() => expect(calls(fetchStub, "PUT")).toHaveLength(1));
    expect(calls(fetchStub, "PUT")[0].body).toEqual({
      enabled: true,
      read_only: null,
      destructive: null,
      description: null,
      live_view: true,
    });
    await waitFor(() =>
      expect(screen.getByTestId("service-live-view-greet")).toHaveTextContent(
        "Set here. The definition says off."
      )
    );
    await user.click(within(screen.getByTestId("service-live-view-greet")).getByRole("switch"));
    await waitFor(() => expect(calls(fetchStub, "PUT")).toHaveLength(2));
    expect(calls(fetchStub, "PUT")[1].body.live_view).toBeNull();
  });

  it("puts the switch back and shows the server's text when a save is refused", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [streamingTool()] }),
      [`PUT ${SETTING}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "stream_daemons_unsafe",
              field: "live_view",
              message: "A live view on a service with daemons needs the daemon statement.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    await user.click(within(row).getByRole("switch"));
    expect(await within(row).findByRole("alert")).toHaveTextContent(
      "A live view on a service with daemons needs the daemon statement."
    );
    expect(within(row).getByRole("switch")).toHaveAttribute("aria-checked", "false");
  });

  it("will not switch a tool on for a service with daemons until the statement is saved", async () => {
    let safe = false;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({
          daemons: [DAEMON],
          stream_needs_daemon_statement: true,
          stream_daemon_safe: safe,
          tools: [streamingTool()],
        }),
      [`PATCH ${SVC}`]: ({ body }) => {
        safe = body.stream_daemon_safe;
        return service({
          daemons: [DAEMON],
          stream_needs_daemon_statement: true,
          stream_daemon_safe: safe,
          tools: [streamingTool()],
        });
      },
    });
    const user = userEvent.setup();
    renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    expect(within(row).getByRole("switch")).toBeDisabled();
    const statement = screen.getByRole("checkbox", { name: /No daemon of this service/ });
    await user.click(statement);
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({ stream_daemon_safe: true });
    await waitFor(() =>
      expect(
        within(screen.getByTestId("service-live-view-greet")).getByRole("switch")
      ).toBeEnabled()
    );
  });

  it("shows the statement when only the published version has daemons", async () => {
    // The draft dropped its daemons; the published version still has them.
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () =>
        service({ daemons: null, stream_needs_daemon_statement: true, tools: [streamingTool()] }),
    });
    renderPage();
    const row = await screen.findByTestId("service-live-view-greet");
    expect(screen.getByRole("checkbox", { name: /No daemon of this service/ })).toBeInTheDocument();
    expect(within(row).getByRole("switch")).toBeDisabled();
  });

  it("shows no daemon statement for a service without daemons", async () => {
    routeFetch(fetchStub, { [`GET ${SVC}`]: () => service({ tools: [streamingTool()] }) });
    renderPage();
    await screen.findByTestId("service-live-view");
    expect(screen.queryByRole("checkbox", { name: /No daemon of this service/ })).toBeNull();
  });

  it("range-checks the rate and the picture size, and saves them with the settings", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [streamingTool()] }),
      [`PATCH ${SVC}`]: ({ body }) =>
        service({
          tools: [streamingTool()],
          stream_max_fps: body.stream_max_fps,
          stream_max_frame_bytes: body.stream_max_frame_bytes,
        }),
    });
    const user = userEvent.setup();
    renderPage();
    const fps = await screen.findByLabelText("Pictures per second");
    expect(fps).toHaveValue("10");
    await user.clear(fps);
    await user.type(fps, "99");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(
      await screen.findByText("The pictures per second must be a whole number from 1 to 30.")
    ).toBeInTheDocument();
    expect(calls(fetchStub, "PATCH")).toEqual([]);
    await user.clear(fps);
    await user.type(fps, "5");
    const size = screen.getByLabelText("Largest picture (bytes)");
    await user.clear(size);
    await user.type(size, "100000");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(calls(fetchStub, "PATCH")).toHaveLength(1));
    expect(calls(fetchStub, "PATCH")[0].body).toEqual({
      stream_max_fps: 5,
      stream_max_frame_bytes: 100000,
    });
  });
});
