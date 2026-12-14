/**
 * Sociable tests for NativeEditPanel — `EditServerModal`'s replacement
 *plain `InlinePanel` content instead of a `ConfirmModal`.
 * Restored. The panel carries
 * Name/Base URL only — every auth field lives in `AuthConfigSection` — and
 * its Save patches `display_name`/`base_url` and nothing else.
 *
 * Cluster: NativeEditPanel → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */
import type { McpServerResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { NativeEditPanel } from "./NativeEditPanel";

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

const OAUTH_SERVER: McpServerResponse = {
  id: "srv-1",
  display_name: "Jira",
  base_url: "https://mcp.example.com",
  kind: "native_mcp",
  auth_type: "oauth",
  oauth_authorize_url: null,
  oauth_token_url: null,
  oauth_client_id: null,
  oauth_scopes: ["read:jira-work"],
  has_oauth_client_secret: false,
  has_static_api_key: false,
  manifest_refreshed_at: null,
  created_at: "2026-01-01T00:00:00Z",
} as McpServerResponse;

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPanel(server: McpServerResponse, onSaved = vi.fn(), onCancel = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <NativeEditPanel server={server} onCancel={onCancel} onSaved={onSaved} />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

const STATIC_SERVER = {
  ...OAUTH_SERVER,
  auth_type: "static_api_key",
  has_static_api_key: true,
} as McpServerResponse;

const AUTH_FIELD_LABELS = [
  "Static API Key",
  "Authorize URL",
  "Token URL",
  "Client ID",
  "Client Secret",
  "Scopes",
];

function expectNoAuthFields() {
  for (const label of AUTH_FIELD_LABELS) {
    expect(screen.queryByLabelText(label)).not.toBeInTheDocument();
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  }
  expect(screen.queryByText("••••••••••••")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
}

function patchBody(callIndex = 0): Record<string, unknown> {
  const call = fetchStub.mock.calls[callIndex];
  expect(call[1]?.method).toBe("PATCH");
  return JSON.parse(call[1]?.body as string);
}

describe("NativeEditPanel", () => {
  it("pre-fills Name/Base URL and shows no auth field for an OAuth server", () => {
    renderPanel({ ...OAUTH_SERVER, has_oauth_client_secret: true } as McpServerResponse);

    expect(screen.getByLabelText("Name")).toHaveValue("Jira");
    expect(screen.getByLabelText("Base URL")).toHaveValue("https://mcp.example.com");
    expectNoAuthFields();
  });

  it("shows no auth field for a static_api_key server, with or without a stored key", () => {
    const { unmount } = renderPanel(STATIC_SERVER);
    expectNoAuthFields();
    unmount();

    renderPanel({ ...STATIC_SERVER, has_static_api_key: false } as McpServerResponse);
    expectNoAuthFields();
  });

  it("Cancel calls onCancel without saving", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    renderPanel(OAUTH_SERVER, vi.fn(), onCancel);

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it.each([
    ["an OAuth server", OAUTH_SERVER],
    ["a static_api_key server", STATIC_SERVER],
  ])("Save on %s patches display_name/base_url only — no auth field rides along", async (_label, server) => {
    const user = userEvent.setup();
    const updated = { ...server, display_name: "Jira 2", base_url: "https://mcp2.example.com" };
    fetchStub.mockResolvedValueOnce(jsonResponse(updated));
    const onSaved = vi.fn();
    renderPanel(server, onSaved);

    await user.clear(screen.getByLabelText("Name"));
    await user.type(screen.getByLabelText("Name"), "  Jira 2 ");
    await user.clear(screen.getByLabelText("Base URL"));
    await user.type(screen.getByLabelText("Base URL"), "https://mcp2.example.com");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(updated));
    expect(fetchStub).toHaveBeenCalledTimes(1);
    expect(patchBody()).toEqual({
      display_name: "Jira 2",
      base_url: "https://mcp2.example.com",
    });
  });

  it("reports dirty only while Name or Base URL differ from the server row", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();
    localStorage.setItem("collhive_token", "test-token");
    render(
      <Wrapper>
        <NativeEditPanel
          server={OAUTH_SERVER}
          onCancel={vi.fn()}
          onSaved={vi.fn()}
          onDirtyChange={onDirtyChange}
        />
      </Wrapper>
    );

    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    await user.type(screen.getByLabelText("Name"), "X");
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await user.type(screen.getByLabelText("Name"), "{Backspace}");
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    await user.type(screen.getByLabelText("Base URL"), "/v2");
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  });

  it("shows a validation error and never saves when Name/Base URL are blank", async () => {
    const user = userEvent.setup();
    renderPanel(OAUTH_SERVER);

    await user.clear(screen.getByLabelText("Name"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Name and base URL are required.")).toBeInTheDocument();
    expect(fetchStub).not.toHaveBeenCalled();
  });
});
