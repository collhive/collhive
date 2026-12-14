/**
 * Sociable tests for the Audit Logs "OAuth Events" tab (OAuthEventsTab).
 *
 * Cluster: OAuthEventsTab → useClient (real) → fetch (seam).
 *
 * External seams mocked: fetch, next/navigation.
 *
 * `mcp_server_id` is nullable
 * (`ON DELETE SET NULL`) with `mcp_server_name` denormalised alongside it.
 * Pins the two reader-side behaviours added for that: the server column
 * renders the denormalised name with a "(deleted)" marker when the id is
 * null, and the "Review scope configuration →" link (only rendered for
 * `oauth_missing_scope_observed` events) is absent when there is no live
 * server to link to.
 */

import type { OauthEventResponse } from "@collhive/types";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { OAuthEventsTab } from "./OAuthEventsTab";

// ── Hoist fetch stub ───────────────────────────────────────────────────────────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeEvent(overrides: Partial<OauthEventResponse>): OauthEventResponse {
  return {
    id: "evt-1",
    timestamp: "2026-09-03T00:00:00Z",
    user_id: "11111111-1111-1111-1111-111111111111",
    user_email: "owner@example.com",
    user_display_name: "Owner",
    mcp_server_id: "22222222-2222-2222-2222-222222222222",
    mcp_server_name: "Live Server",
    event_type: "consent_initial",
    payload: null,
    ...overrides,
  };
}

// A live server, no history quirk — the baseline "everything present" case.
const LIVE_SERVER_EVENT = makeEvent({
  id: "evt-live",
  mcp_server_id: "22222222-2222-2222-2222-222222222222",
  mcp_server_name: "Live Server",
  event_type: "oauth_missing_scope_observed",
  payload: { tool_name: "list_issues", missing_scopes: ["issues:write"] },
});

// The server has since been deleted — mcp_server_id is NULL,
// mcp_server_name survives as the denormalised snapshot.
const DELETED_SERVER_EVENT = makeEvent({
  id: "evt-deleted-server",
  mcp_server_id: null,
  mcp_server_name: "Gone Server",
  event_type: "oauth_missing_scope_observed",
  payload: { tool_name: "list_issues", missing_scopes: ["issues:write"] },
});

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  localStorage.setItem("collhive_token", "test-token");
});

function setupFetch(events: OauthEventResponse[]) {
  fetchStub.mockImplementation((input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url.includes("/api/admin/audit/oauth-events")) {
      return Promise.resolve(jsonResponse(events));
    }
    return Promise.resolve(jsonResponse({}, 404));
  });
}

describe("OAuthEventsTab — deleted-server rendering", () => {
  it("renders the denormalised server name for a live server, with no '(deleted)' marker", async () => {
    setupFetch([LIVE_SERVER_EVENT]);

    render(
      <Wrapper>
        <OAuthEventsTab />
      </Wrapper>
    );

    await waitFor(() => {
      expect(screen.getByText("Live Server")).toBeInTheDocument();
    });
    expect(screen.queryByText("(deleted)")).not.toBeInTheDocument();
  });

  it("renders the denormalised server name plus a '(deleted)' marker when mcp_server_id is null", async () => {
    setupFetch([DELETED_SERVER_EVENT]);

    render(
      <Wrapper>
        <OAuthEventsTab />
      </Wrapper>
    );

    await waitFor(() => {
      expect(screen.getByText("Gone Server")).toBeInTheDocument();
    });
    expect(screen.getByText("(deleted)")).toBeInTheDocument();
  });

  it("omits the 'Review scope configuration' link when mcp_server_id is null", async () => {
    setupFetch([DELETED_SERVER_EVENT]);

    render(
      <Wrapper>
        <OAuthEventsTab />
      </Wrapper>
    );

    const row = await screen.findByText("Gone Server");
    fireEvent.click(row.closest("tr") as HTMLElement);

    await waitFor(() => {
      expect(screen.getByText(/Missing scopes detected on tool/)).toBeInTheDocument();
    });
    expect(screen.queryByText("Review scope configuration →")).not.toBeInTheDocument();
  });

  it("renders the 'Review scope configuration' link when mcp_server_id is present", async () => {
    setupFetch([LIVE_SERVER_EVENT]);

    render(
      <Wrapper>
        <OAuthEventsTab />
      </Wrapper>
    );

    const row = await screen.findByText("Live Server");
    fireEvent.click(row.closest("tr") as HTMLElement);

    const link = await screen.findByText("Review scope configuration →");
    expect(link.closest("a")).toHaveAttribute(
      "href",
      "/admin/tools/mcp-servers?server=22222222-2222-2222-2222-222222222222"
    );
  });
});

describe("OAuthEventsTab — a refused consent claim", () => {
  it("labels a consent_claim_refused event", async () => {
    setupFetch([
      makeEvent({
        id: "evt-claim-refused",
        event_type: "consent_claim_refused",
        payload: { claimant_user_id: "33333333-3333-3333-3333-333333333333" },
      }),
    ]);

    render(
      <Wrapper>
        <OAuthEventsTab />
      </Wrapper>
    );

    expect(await screen.findByText("Claim refused")).toBeInTheDocument();
  });
});
