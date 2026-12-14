/**
 * "Connect your account" on MCP Servers for an OAuth server.
 *
 * An admin-initiated call to an OAuth server runs as the admin's own token;
 * with none, Refresh Manifest answers 400 with `detail: {code:
 * "needs_admin_oauth_connect", message}` and Test Connection sets
 * `needs_admin_oauth_connect`. The page then offers "Connect your account",
 * which opens the existing consent flow in a popup, and retries the action
 * once the callback page reports success. The page hands over a
 * one-time claim handle; nothing is stored (here: `connected` stays false)
 * until the portal claims it — `POST /api/oauth/consents/claim`.
 *
 * External seams mocked (and ONLY these): fetch, next/navigation,
 * `window.open` (the popup) and the callback page's `postMessage` (a
 * `MessageEvent` dispatched on `window`, as the real callback page posts it
 * to its opener).
 */

import type { McpServerResponse } from "@collhive/types";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { McpServersPageInner } from "./McpServersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const searchParamsGet = vi.hoisted(() => vi.fn(() => null as string | null));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => ({ get: searchParamsGet }),
  usePathname: () => "/admin/tools/mcp-servers",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const BACKEND_ORIGIN = "https://collhive.example.com";
const AUTHORIZE_URL =
  "https://idp.example.com/authorize?response_type=code&client_id=c-1" +
  `&redirect_uri=${encodeURIComponent(`${BACKEND_ORIGIN}/api/oauth/mcp/n-1/callback`)}` +
  "&state=st-1";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function oauthServer(overrides: Partial<McpServerResponse> = {}): McpServerResponse {
  return {
    id: "n-1",
    name: "github",
    display_name: "GitHub",
    base_url: "https://api.githubcopilot.com/mcp/",
    kind: "native_mcp",
    auth_type: "oauth",
    enabled: true,
    oauth_authorize_url: "https://idp.example.com/authorize",
    oauth_token_url: "https://idp.example.com/token",
    oauth_client_id: "c-1",
    oauth_scopes: ["repo"],
    has_oauth_client_secret: true,
    manifest_refreshed_at: null,
    created_at: "2026-10-07T00:00:00Z",
    updated_at: "2026-10-07T00:00:00Z",
    ...overrides,
  } as McpServerResponse;
}

const CONNECT_SKIP = {
  detail: {
    code: "needs_admin_oauth_connect",
    message: "'GitHub' uses OAuth — connect your own account to this server",
  },
};

interface Calls {
  refresh: number;
  test: number;
  connect: number;
  /** Bodies of every `POST /api/oauth/consents/claim`. */
  claims: unknown[];
}

/** The callback page's success message: the one-time claim handle. */
const SUCCESS = {
  type: "collhive-oauth-callback",
  success: true,
  server_id: "n-1",
  claim_handle: "handle-1",
};

function stubFetch({
  connected,
  authorizeUrl = AUTHORIZE_URL,
  refreshAfterConnect,
  testAfterConnect,
  claimRefused = false,
}: {
  connected: { value: boolean };
  /** The claim endpoint refuses (400 `consent_claim_invalid`). */
  claimRefused?: boolean;
  authorizeUrl?: string;
  /** Overrides the refresh's answer once connected (e.g. an upstream failure). */
  refreshAfterConnect?: () => Response;
  /** Overrides Test connection's answer once connected. */
  testAfterConnect?: () => Response;
}): Calls {
  const calls: Calls = { refresh: 0, test: 0, connect: 0, claims: [] };
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (/\/api\/admin\/tools\/mcp-servers\/n-1\/refresh$/.test(url) && method === "POST") {
      calls.refresh += 1;
      if (connected.value && refreshAfterConnect) return Promise.resolve(refreshAfterConnect());
      return Promise.resolve(
        connected.value
          ? jsonResponse({
              tool_count: 2,
              manifest_refreshed_at: "2026-10-07T10:00:00Z",
              reclassified_count: 0,
              removed_tools_in_use: [],
            })
          : jsonResponse(CONNECT_SKIP, 400)
      );
    }
    if (/\/api\/admin\/tools\/mcp-servers\/n-1\/test$/.test(url) && method === "POST") {
      calls.test += 1;
      if (connected.value && testAfterConnect) return Promise.resolve(testAfterConnect());
      return Promise.resolve(
        jsonResponse(
          connected.value
            ? { reachable: true, tool_count: 2, latency_ms: 5, needs_admin_oauth_connect: false }
            : {
                reachable: false,
                error: CONNECT_SKIP.detail.message,
                needs_admin_oauth_connect: true,
              }
        )
      );
    }
    if (
      /\/api\/admin\/tools\/mcp-servers\/n-1\/connect-my-account$/.test(url) &&
      method === "POST"
    ) {
      calls.connect += 1;
      return Promise.resolve(jsonResponse({ authorize_url: authorizeUrl, state: "st-1" }));
    }
    if (/\/api\/oauth\/consents\/claim$/.test(url) && method === "POST") {
      calls.claims.push(JSON.parse(String(init?.body)));
      if (claimRefused) {
        return Promise.resolve(
          jsonResponse(
            {
              detail: {
                code: "consent_claim_invalid",
                message: "This connection could not be finished. Start the connection again.",
              },
            },
            400
          )
        );
      }
      // The claim is what stores the admin's token.
      connected.value = true;
      return Promise.resolve(
        jsonResponse({ mcp_server_id: "n-1", mcp_server_display_name: "GitHub" })
      );
    }
    if (/\/api\/admin\/tools\/mcp-servers\/n-1$/.test(url) && method === "PATCH") {
      return Promise.resolve(jsonResponse(oauthServer()));
    }
    if (/\/api\/admin\/tools\/mcp-servers($|\?)/.test(url) && method === "GET") {
      return Promise.resolve(jsonResponse([oauthServer()]));
    }
    // tenant config and anything else the page loads.
    return Promise.resolve(jsonResponse({}));
  });
  return calls;
}

interface FakePopup {
  closed: boolean;
  location: { href: string };
  close: () => void;
}

let popup: FakePopup;
const openStub = vi.fn();

function postCallback(data: unknown, origin = BACKEND_ORIGIN) {
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, origin }));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(<McpServersPageInner />, {
    wrapper: ({ children }: { children: ReactNode }) => <AuthProvider>{children}</AuthProvider>,
  });
}

async function openRowMenuItem(user: ReturnType<typeof userEvent.setup>, item: string) {
  await screen.findByText("GitHub");
  await user.click(screen.getByRole("button", { name: "Actions for GitHub" }));
  await user.click(screen.getByRole("menuitem", { name: item }));
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  searchParamsGet.mockReset();
  searchParamsGet.mockReturnValue(null);
  localStorage.clear();
  popup = {
    closed: false,
    location: { href: "" },
    close: vi.fn(() => {
      popup.closed = true;
    }),
  };
  openStub.mockReset();
  openStub.mockImplementation(() => popup);
  vi.stubGlobal("open", openStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.stubGlobal("fetch", fetchStub);
});

describe("McpServersPageInner — Connect your account", () => {
  it("a refused Refresh Manifest offers Connect; after the consent succeeds the refresh is retried", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({ connected });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");

    const prompt = await screen.findByText(
      "GitHub uses OAuth. Connect your account to load its tools."
    );
    expect(prompt).toBeInTheDocument();
    expect(calls.refresh).toBe(1);

    await user.click(screen.getByRole("button", { name: "Connect your account" }));

    // The popup was opened blank in the click, then sent to the authorize URL.
    expect(openStub).toHaveBeenCalledTimes(1);
    expect(openStub.mock.calls[0][0]).toBe("");
    // Its own window name (server id + nonce), never one shared by two prompts.
    expect(openStub.mock.calls[0][1]).toMatch(/^collhive-mcp-oauth-n-1-[a-z0-9]+$/);
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));
    expect(calls.connect).toBe(1);

    // The admin approves at the IdP; the callback page hands over the handle,
    // which the portal claims — that is what stores the token.
    postCallback(SUCCESS);

    await waitFor(() => expect(calls.refresh).toBe(2));
    expect(calls.claims).toEqual([{ handle: "handle-1" }]);
    expect(await screen.findByText("Refreshed just now")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByText("GitHub uses OAuth. Connect your account to load its tools.")
      ).not.toBeInTheDocument()
    );
  });

  it("a Test Connection with the marker offers Connect in its panel; after the consent the test is retried", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({ connected });
    renderPage();

    await openRowMenuItem(user, "Test Connection");

    await screen.findByText(/connect your own account to this server/);
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));

    postCallback(SUCCESS);

    await waitFor(() => expect(calls.test).toBe(2));
    expect(await screen.findByText(/Reachable/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect your account" })).not.toBeInTheDocument();
  });

  it("ignores a message from another origin, and a popup closed before consenting retries nothing", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      const connected = { value: false };
      const calls = stubFetch({ connected });
      renderPage();

      await openRowMenuItem(user, "Refresh Manifest");
      await user.click(await screen.findByRole("button", { name: "Connect your account" }));
      await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));

      // A look-alike message from some other page is not the callback.
      postCallback(SUCCESS, "https://evil.example.com");
      // The admin closes the popup without approving.
      popup.closed = true;
      await act(async () => {
        vi.advanceTimersByTime(600);
      });

      expect(
        await screen.findByText("The connection was not completed. Try again.")
      ).toBeInTheDocument();
      expect(calls.refresh).toBe(1);
      expect(calls.claims).toEqual([]);
      expect(
        screen.getByText("GitHub uses OAuth. Connect your account to load its tools.")
      ).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("saving OAuth for a server with no manifest fetches it as the admin, and with no token offers Connect", async () => {
    const user = userEvent.setup();
    searchParamsGet.mockImplementation((key: string) => (key === "server" ? "n-1" : null));
    const calls = stubFetch({ connected: { value: false } });
    renderPage();

    await user.click(await screen.findByRole("button", { name: "Save Auth" }));

    await waitFor(() => expect(calls.refresh).toBe(1));
    expect(
      await screen.findByText("GitHub uses OAuth. Connect your account to load its tools.")
    ).toBeInTheDocument();
  });

  it("a failed retry after connecting is shown in the prompt, not swallowed", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({
      connected,
      refreshAfterConnect: () =>
        jsonResponse({ detail: "Manifest fetch failed: tools/list returned HTTP 500" }, 502),
    });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));
    postCallback(SUCCESS);

    await waitFor(() => expect(calls.refresh).toBe(2));
    expect(
      await screen.findByText("Manifest fetch failed: tools/list returned HTTP 500")
    ).toBeInTheDocument();
  });

  it("a failed Test Connection retry after connecting is shown in the panel's prompt", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({
      connected,
      testAfterConnect: () => jsonResponse({ detail: "Internal Server Error" }, 500),
    });
    renderPage();

    await openRowMenuItem(user, "Test Connection");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));
    postCallback(SUCCESS);

    await waitFor(() => expect(calls.test).toBe(2));
    expect(await screen.findByText("Internal Server Error")).toBeInTheDocument();
  });

  it("ignores a callback message for another server, and success:false says not completed", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({ connected });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));

    postCallback({ ...SUCCESS, server_id: "other-server" });
    // Still waiting: no retry, still connecting.
    expect(calls.refresh).toBe(1);
    expect(screen.getByRole("button", { name: "Connecting…" })).toBeInTheDocument();

    postCallback({ type: "collhive-oauth-callback", success: false, server_id: "n-1" });
    expect(
      await screen.findByText("The connection was not completed. Try again.")
    ).toBeInTheDocument();
    expect(calls.refresh).toBe(1);
  });

  it("a refused claim shows its reason and retries nothing", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({ connected, claimRefused: true });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));
    postCallback(SUCCESS);

    expect(
      await screen.findByText("This connection could not be finished. Start the connection again.")
    ).toBeInTheDocument();
    expect(calls.claims).toEqual([{ handle: "handle-1" }]);
    expect(calls.refresh).toBe(1);
  });

  it("a success message without a claim handle stores nothing and claims nothing", async () => {
    const user = userEvent.setup();
    const connected = { value: false };
    const calls = stubFetch({ connected });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE_URL));
    postCallback({ type: "collhive-oauth-callback", success: true, server_id: "n-1" });

    expect(
      await screen.findByText("The connection was not completed. Try again.")
    ).toBeInTheDocument();
    expect(calls.claims).toEqual([]);
    expect(calls.refresh).toBe(1);
  });

  it("a blocked popup says to allow popups, and asks the backend for nothing", async () => {
    const user = userEvent.setup();
    const calls = stubFetch({ connected: { value: false } });
    openStub.mockImplementation(() => null);
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));

    expect(await screen.findByText(/^Popup blocked\. Allow popups for /)).toBeInTheDocument();
    expect(calls.connect).toBe(0);
  });

  it("refuses to load a non-http(s) authorize URL into the popup", async () => {
    const user = userEvent.setup();
    const calls = stubFetch({
      connected: { value: false },
      authorizeUrl: "javascript:alert(document.cookie)",
    });
    renderPage();

    await openRowMenuItem(user, "Refresh Manifest");
    await user.click(await screen.findByRole("button", { name: "Connect your account" }));

    expect(
      await screen.findByText("Refused to open a non-http(s) authorize URL.")
    ).toBeInTheDocument();
    expect(calls.connect).toBe(1);
    expect(popup.location.href).toBe("");
    expect(popup.close).toHaveBeenCalled();
  });
});
