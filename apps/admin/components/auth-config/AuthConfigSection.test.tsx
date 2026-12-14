/**
 * Sociable tests for AuthConfigSection — the real, functioning auth-editing
 * surface for a native MCP server (rendered alongside NativeEditPanel on
 * the edit page). Covers the new credential_scope/
 * credential_scheme/credential_header fields shown for a static_api_key
 * server, "next to the key". The field order is
 * Scope → Static API Key (Shared only) → Header Scheme → Header Name.
 *
 * Cluster: AuthConfigSection → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */
import type { McpServerResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { AuthConfigSection } from "./AuthConfigSection";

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

const STATIC_SERVER: McpServerResponse = {
  id: "srv-1",
  display_name: "Acme",
  base_url: "https://mcp.example.com",
  kind: "native_mcp",
  auth_type: "static_api_key",
  oauth_authorize_url: null,
  oauth_token_url: null,
  oauth_client_id: null,
  oauth_scopes: null,
  has_oauth_client_secret: false,
  has_static_api_key: true,
  credential_scope: "shared",
  credential_scheme: "bearer",
  credential_header: "Authorization",
  manifest_refreshed_at: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as McpServerResponse;

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderSection(server: McpServerResponse, onSaved = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockResolvedValue(jsonResponse({ public_url: null }));
  return render(
    <Wrapper>
      <AuthConfigSection server={server} onSaved={onSaved} />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("AuthConfigSection — static_api_key credential fields", () => {
  it("shows Scope/Header Scheme fields, defaulted from the server row", () => {
    renderSection(STATIC_SERVER);

    expect(screen.getByLabelText("Scope")).toHaveValue("shared");
    expect(screen.getByLabelText("Header Scheme")).toHaveValue("bearer");
    // Header Name is only shown for the "header" scheme.
    expect(screen.queryByLabelText("Header Name")).not.toBeInTheDocument();
  });

  it("switching scope to per_user updates the help text", async () => {
    const user = userEvent.setup();
    renderSection(STATIC_SERVER);

    await user.selectOptions(screen.getByLabelText("Scope"), "per_user");
    expect(screen.getByText(/prompted right there in the chat/i)).toBeInTheDocument();
  });

  it("switching scheme to header reveals the Header Name field", async () => {
    const user = userEvent.setup();
    renderSection(STATIC_SERVER);

    await user.selectOptions(screen.getByLabelText("Header Scheme"), "header");
    expect(screen.getByLabelText("Header Name")).toBeInTheDocument();
  });

  it("Save Auth sends credential_scope/scheme/header in the PATCH body", async () => {
    const user = userEvent.setup();
    const onSaved = vi.fn();
    renderSection(STATIC_SERVER, onSaved);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(
      jsonResponse({ ...STATIC_SERVER, credential_scope: "per_user" })
    );

    await user.selectOptions(screen.getByLabelText("Scope"), "per_user");
    await user.selectOptions(screen.getByLabelText("Header Scheme"), "header");
    await user.clear(screen.getByLabelText("Header Name"));
    await user.type(screen.getByLabelText("Header Name"), "X-Api-Key");
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const patchCall = fetchStub.mock.calls.find(
      (call) => (call[1] as RequestInit | undefined)?.method === "PATCH"
    );
    expect(patchCall).toBeDefined();
    const body = JSON.parse((patchCall?.[1] as RequestInit).body as string);
    expect(body.credential_scope).toBe("per_user");
    expect(body.credential_scheme).toBe("header");
    expect(body.credential_header).toBe("X-Api-Key");
  });

  it("blank Header Name falls back to Authorization on save", async () => {
    const user = userEvent.setup();
    renderSection(STATIC_SERVER);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(jsonResponse(STATIC_SERVER));

    await user.selectOptions(screen.getByLabelText("Header Scheme"), "header");
    await user.clear(screen.getByLabelText("Header Name"));
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    await waitFor(() => {
      const patchCall = fetchStub.mock.calls.find(
        (call) => (call[1] as RequestInit | undefined)?.method === "PATCH"
      );
      expect(patchCall).toBeDefined();
    });
    const patchCall = fetchStub.mock.calls.find(
      (call) => (call[1] as RequestInit | undefined)?.method === "PATCH"
    );
    const body = JSON.parse((patchCall?.[1] as RequestInit).body as string);
    expect(body.credential_header).toBe("Authorization");
  });

  it("an oauth server never shows the credential fields", () => {
    renderSection({ ...STATIC_SERVER, auth_type: "oauth" });
    expect(screen.queryByLabelText("Scope")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Header Scheme")).not.toBeInTheDocument();
  });
});

function label(text: string): HTMLElement {
  return screen.getByText(text, { selector: "label" });
}

function expectInOrder(...els: HTMLElement[]) {
  for (let i = 0; i < els.length - 1; i++) {
    expect(
      els[i].compareDocumentPosition(els[i + 1]) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  }
}

async function savedPatchBody(): Promise<Record<string, unknown>> {
  let patchCall: unknown[] | undefined;
  await waitFor(() => {
    patchCall = fetchStub.mock.calls.find(
      (call) => (call[1] as RequestInit | undefined)?.method === "PATCH"
    );
    expect(patchCall).toBeDefined();
  });
  return JSON.parse((patchCall?.[1] as RequestInit).body as string);
}

describe("AuthConfigSection — static key placement by scope", () => {
  const NO_KEY_SERVER = { ...STATIC_SERVER, has_static_api_key: false } as McpServerResponse;

  it("Shared: Scope → Static API Key → Header Scheme → Header Name", async () => {
    const user = userEvent.setup();
    renderSection(NO_KEY_SERVER);

    await user.selectOptions(screen.getByLabelText("Header Scheme"), "header");
    expect(screen.getByLabelText("Static API Key")).toBeInTheDocument();
    expectInOrder(
      label("Scope"),
      label("Static API Key"),
      label("Header Scheme"),
      label("Header Name")
    );
  });

  it("Shared with a stored key: the masked Change control sits between Scope and Header Scheme", () => {
    renderSection(STATIC_SERVER);

    // A masked key is a labelled group (its label names no
    // single control), so it is found by its group role.
    const change = screen.getByRole("button", { name: "Change" });
    expectInOrder(
      label("Scope"),
      screen.getByRole("group", { name: "Static API Key" }),
      change,
      label("Header Scheme")
    );
  });

  it("Per-user: no Static API Key field at all, and the help text says each employee enters their own", () => {
    renderSection({ ...STATIC_SERVER, credential_scope: "per_user" } as McpServerResponse);

    expect(screen.getByLabelText("Scope")).toHaveValue("per_user");
    expect(screen.queryByText("Static API Key", { selector: "label" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Static API Key")).not.toBeInTheDocument();
    expect(screen.queryByText("••••••••••••")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
    expect(screen.getByText(/prompted right there in the chat/i)).toBeInTheDocument();
    expect(
      screen.getByText(/A shared key stored earlier is removed when Per-user is saved/)
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Header Scheme")).toBeInTheDocument();
  });

  it("toggling Per-user → Shared brings the key field back: masked for a stored key, an input otherwise", async () => {
    const user = userEvent.setup();
    const { unmount } = renderSection(STATIC_SERVER);

    await user.selectOptions(screen.getByLabelText("Scope"), "per_user");
    expect(screen.queryByText("Static API Key", { selector: "label" })).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Scope"), "shared");
    expect(screen.getByRole("group", { name: "Static API Key" })).toBeInTheDocument();
    expect(screen.getByText("••••••••••••")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Change" })).toBeInTheDocument();
    unmount();

    renderSection(NO_KEY_SERVER);
    await user.selectOptions(screen.getByLabelText("Scope"), "per_user");
    expect(screen.queryByLabelText("Static API Key")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Scope"), "shared");
    expect(screen.getByLabelText("Static API Key")).toHaveAttribute("type", "password");
  });

  it("Save with Shared and a typed key sends the key", async () => {
    const user = userEvent.setup();
    renderSection(NO_KEY_SERVER);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(jsonResponse(STATIC_SERVER));

    await user.type(screen.getByLabelText("Static API Key"), "sk-shared");
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    const body = await savedPatchBody();
    expect(body.credential_scope).toBe("shared");
    expect(body.static_api_key).toBe("sk-shared");
  });

  it("Save with Shared and no typed key sends no key", async () => {
    const user = userEvent.setup();
    renderSection(STATIC_SERVER);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(jsonResponse(STATIC_SERVER));

    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    const body = await savedPatchBody();
    expect(body.credential_scope).toBe("shared");
    expect("static_api_key" in body).toBe(false);
  });

  it("Save with Per-user sends no key — even one typed under Shared before switching", async () => {
    const user = userEvent.setup();
    renderSection(NO_KEY_SERVER);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(
      jsonResponse({ ...STATIC_SERVER, credential_scope: "per_user" })
    );

    await user.type(screen.getByLabelText("Static API Key"), "sk-typed-then-hidden");
    await user.selectOptions(screen.getByLabelText("Scope"), "per_user");
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    const body = await savedPatchBody();
    expect(body.credential_scope).toBe("per_user");
    expect("static_api_key" in body).toBe(false);
  });
});

describe("AuthConfigSection — OAuth scope-change warning (moved from NativeEditPanel)", () => {
  const OAUTH_SERVER = {
    ...STATIC_SERVER,
    auth_type: "oauth",
    oauth_authorize_url: "https://idp.example.com/authorize",
    oauth_token_url: "https://idp.example.com/token",
    oauth_client_id: "client-id",
    oauth_scopes: ["read:jira-work"],
    has_oauth_client_secret: true,
    has_static_api_key: false,
  } as McpServerResponse;

  it("no warning while the scopes match the saved ones", () => {
    renderSection(OAUTH_SERVER);
    expect(screen.getByLabelText("Scopes")).toHaveValue("read:jira-work");
    expect(
      screen.queryByText(/signs out every employee connected to this server/i)
    ).not.toBeInTheDocument();
  });

  it("warns once the scopes differ, and the warning goes away when they match again", async () => {
    const user = userEvent.setup();
    renderSection(OAUTH_SERVER);

    await user.type(screen.getByLabelText("Scopes"), " write:jira-work");
    expect(
      screen.getByText(
        "Changing the scopes, issuer, token URL or client signs out every employee connected to this server — they will need to re-authorise."
      )
    ).toBeInTheDocument();

    await user.clear(screen.getByLabelText("Scopes"));
    await user.type(screen.getByLabelText("Scopes"), "read:jira-work");
    expect(
      screen.queryByText(/signs out every employee connected to this server/i)
    ).not.toBeInTheDocument();
  });

  it("Save Auth with changed scopes sends them split on whitespace", async () => {
    const user = userEvent.setup();
    renderSection(OAUTH_SERVER);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(
      jsonResponse({ ...OAUTH_SERVER, oauth_scopes: ["read:jira-work", "write:jira-work"] })
    );

    await user.type(screen.getByLabelText("Scopes"), " write:jira-work");
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    const body = await savedPatchBody();
    expect(body.oauth_scopes).toEqual(["read:jira-work", "write:jira-work"]);
  });
});

describe("AuthConfigSection — values discovered on save", () => {
  const NEW_OAUTH_SERVER = {
    ...STATIC_SERVER,
    auth_type: "none",
    has_static_api_key: false,
  } as McpServerResponse;

  it("after a save, shows the discovered endpoints, client and scopes the server stored", async () => {
    const user = userEvent.setup();
    const onSaved = vi.fn();
    renderSection(NEW_OAUTH_SERVER, onSaved);
    fetchStub.mockResolvedValueOnce(jsonResponse({ public_url: null }));
    fetchStub.mockResolvedValueOnce(
      jsonResponse({
        ...NEW_OAUTH_SERVER,
        auth_type: "oauth",
        oauth_authorize_url: "https://auth.example.com/authorize",
        oauth_token_url: "https://auth.example.com/token",
        oauth_client_id: "dcr-client-1",
        oauth_scopes: ["files:read", "files:write"],
        has_oauth_client_secret: true,
        oauth_discovered_fields: ["authorize_url", "token_url", "scopes", "client_id"],
      })
    );

    await user.selectOptions(screen.getByLabelText("Type"), "oauth");
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    const body = await savedPatchBody();
    // Left empty: sent as "" — the backend discovers and registers them.
    expect(body.oauth_authorize_url).toBe("");
    expect(body.oauth_client_id).toBe("");
    await waitFor(() =>
      expect(screen.getByLabelText("Authorize URL")).toHaveValue(
        "https://auth.example.com/authorize"
      )
    );
    expect(screen.getByLabelText("Token URL")).toHaveValue("https://auth.example.com/token");
    expect(screen.getByLabelText("Client ID")).toHaveValue("dcr-client-1");
    expect(screen.getByLabelText("Scopes")).toHaveValue("files:read files:write");
  });
});
