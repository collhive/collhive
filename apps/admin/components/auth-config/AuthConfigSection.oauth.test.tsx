/**
 * Sociable tests for the OAuth form of AuthConfigSection (optional fields sent as discovery (`""`), the discovered values and
 * their provenance, Re-discover (changes, the issuer-changed 422, the
 * sign-out warning) and the server's refusals rendered by field.
 *
 * Cluster: AuthConfigSection → OAuthSettingsFields → OAuthProvenance /
 * OAuthRediscover → useClient (real) → fetch (seam, URL-routed).
 * External seams mocked: fetch, next/navigation.
 */
import type { McpServerResponse } from "@collhive/types";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

const BASE: McpServerResponse = {
  id: "srv-1",
  name: "files",
  display_name: "Files",
  base_url: "https://mcp.example.com/mcp",
  kind: "native_mcp",
  auth_type: "oauth",
  enabled: true,
  oauth_authorize_url: null,
  oauth_token_url: null,
  oauth_client_id: null,
  oauth_scopes: null,
  has_oauth_client_secret: false,
  has_static_api_key: false,
  credential_scope: "shared",
  credential_scheme: "bearer",
  credential_header: "Authorization",
  manifest_refreshed_at: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as McpServerResponse;

const DISCOVERED: McpServerResponse = {
  ...BASE,
  oauth_authorize_url: "https://auth.example.com/authorize",
  oauth_token_url: "https://auth.example.com/token",
  oauth_client_id: "dcr-client-1",
  oauth_scopes: ["files:read", "files:write"],
  has_oauth_client_secret: true,
  oauth_issuer: "https://auth.example.com",
  oauth_discovered_at: "2026-01-01T09:00:00Z",
  oauth_discovered_fields: ["authorize_url", "token_url", "scopes", "client_id"],
  oauth_token_endpoint_auth_method: "client_secret_post",
  oauth_pkce_s256: true,
} as McpServerResponse;

type Route = (init: RequestInit | undefined) => Response;

/** Route fetch by method + path; tenant config always answers. */
function routes(table: Record<string, Route>) {
  fetchStub.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    const key = `${init?.method ?? "GET"} ${url.pathname}`;
    if (url.pathname === "/api/admin/tenant/config" || url.pathname.endsWith("/tenant/config")) {
      return Promise.resolve(jsonResponse({ public_url: "https://collhive.example.com" }));
    }
    const route = table[key];
    if (!route) return Promise.resolve(jsonResponse({ detail: `unrouted ${key}` }, 404));
    return Promise.resolve(route(init));
  });
}

function refusal(code: string, field: string | null, message: string) {
  return { code, field, message };
}

function patchBodies(): Record<string, unknown>[] {
  return fetchStub.mock.calls
    .filter((call) => (call[1] as RequestInit | undefined)?.method === "PATCH")
    .map((call) => JSON.parse((call[1] as RequestInit).body as string));
}

function renderSection(server: McpServerResponse, onSaved = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <AuthConfigSection server={server} onSaved={onSaved} />
    </AuthProvider>
  );
  return onSaved;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("optional fields", () => {
  it("helper text says every OAuth field may be left empty", () => {
    routes({});
    renderSection(BASE);
    expect(screen.getByLabelText("Authorize URL")).toHaveAccessibleDescription(
      "Optional. Leave empty to discover from the server."
    );
    expect(screen.getByLabelText("Client ID")).toHaveAccessibleDescription(
      "Optional. Leave Client ID empty to register CollHive automatically, if the server supports it."
    );
  });

  it('sends empty fields as discovery: "" for the URLs and Client ID, [] for scopes', async () => {
    const user = userEvent.setup();
    routes({ "PATCH /api/admin/tools/mcp-servers/srv-1": () => jsonResponse(DISCOVERED) });
    renderSection(BASE);

    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    const [body] = patchBodies();
    expect(body.oauth_authorize_url).toBe("");
    expect(body.oauth_token_url).toBe("");
    expect(body.oauth_client_id).toBe("");
    expect(body.oauth_scopes).toEqual([]);
  });

  it('clearing a stored field sends "" for it and the stored values for the rest', async () => {
    const user = userEvent.setup();
    routes({ "PATCH /api/admin/tools/mcp-servers/srv-1": () => jsonResponse(DISCOVERED) });
    renderSection(DISCOVERED);

    await user.clear(screen.getByLabelText("Token URL"));
    await user.click(screen.getByRole("button", { name: "Save Auth" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    const [body] = patchBodies();
    expect(body.oauth_token_url).toBe("");
    expect(body.oauth_authorize_url).toBe("https://auth.example.com/authorize");
    expect(body.oauth_client_id).toBe("dcr-client-1");
    expect(body.oauth_scopes).toEqual(["files:read", "files:write"]);
  });
});

describe("discovered values for review", () => {
  it("tags each discovered field, the registered client, and shows the provenance", () => {
    routes({});
    renderSection(DISCOVERED);

    expect(screen.getAllByText("Discovered")).toHaveLength(3);
    expect(screen.getByText("Registered automatically")).toBeInTheDocument();
    const review = screen.getByRole("region", { name: "Discovered OAuth settings" });
    expect(within(review).getByText("https://auth.example.com")).toBeInTheDocument();
    expect(within(review).getByText(/Discovered from/)).toBeInTheDocument();
    expect(within(review).getByText("Used")).toBeInTheDocument();
    expect(
      within(review).getByText("Client secret in the request body (client_secret_post)")
    ).toBeInTheDocument();
  });

  it("a server entered by hand says so, has no tags and offers no Re-discover", () => {
    routes({});
    renderSection({
      ...BASE,
      oauth_authorize_url: "https://idp.example.com/authorize",
      oauth_token_url: "https://idp.example.com/token",
      oauth_client_id: "c",
      has_oauth_client_secret: true,
    } as McpServerResponse);

    expect(screen.getByText("Entered manually — nothing was discovered")).toBeInTheDocument();
    expect(screen.getByText("Not used")).toBeInTheDocument();
    expect(screen.queryByText("Discovered")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Re-discover" })).not.toBeInTheDocument();
  });

  it("a public client shows its auth method", () => {
    routes({});
    renderSection({
      ...DISCOVERED,
      has_oauth_client_secret: false,
      oauth_token_endpoint_auth_method: "none",
    } as McpServerResponse);
    expect(screen.getByText("Public client — no secret (none)")).toBeInTheDocument();
  });
});

describe("Re-discover", () => {
  it("shows the changes inline, the sign-out outcome, and the stored values", async () => {
    const user = userEvent.setup();
    const updated = {
      ...DISCOVERED,
      oauth_token_url: "https://auth.example.com/v2/token",
      oauth_scopes: ["files:read"],
    };
    routes({
      "POST /api/admin/tools/mcp-servers/srv-1/rediscover-oauth": () =>
        jsonResponse({
          server: updated,
          changes: [
            {
              field: "token_url",
              old: "https://auth.example.com/token",
              new: "https://auth.example.com/v2/token",
            },
            { field: "scopes", old: ["files:read", "files:write"], new: ["files:read"] },
          ],
          client_registered: false,
          tokens_invalidated: true,
        }),
    });
    const onSaved = renderSection(DISCOVERED);

    await user.click(screen.getByRole("button", { name: "Re-discover" }));

    expect(await screen.findByText("https://auth.example.com/v2/token")).toBeInTheDocument();
    expect(screen.getByText("files:read files:write")).toBeInTheDocument();
    expect(
      screen.getByText(/Every employee connected to this server was signed out/)
    ).toBeInTheDocument();
    expect(onSaved).toHaveBeenCalledWith(updated);
    expect(screen.getByLabelText("Token URL")).toHaveValue("https://auth.example.com/v2/token");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says when nothing changed", async () => {
    const user = userEvent.setup();
    routes({
      "POST /api/admin/tools/mcp-servers/srv-1/rediscover-oauth": () =>
        jsonResponse({
          server: DISCOVERED,
          changes: [],
          client_registered: false,
          tokens_invalidated: false,
        }),
    });
    renderSection(DISCOVERED);

    await user.click(screen.getByRole("button", { name: "Re-discover" }));
    expect(await screen.findByText(/Nothing changed/)).toBeInTheDocument();
  });

  it("shows the issuer-changed refusal (by its code) with what to do, secret included", async () => {
    const user = userEvent.setup();
    const message =
      "the authorization server changed to https://evil.example.net — re-enter the Client ID and secret for it, or clear them to register";
    routes({
      "POST /api/admin/tools/mcp-servers/srv-1/rediscover-oauth": () =>
        jsonResponse({ detail: refusal("oauth_issuer_changed", "client_id", message) }, 422),
    });
    const onSaved = renderSection(DISCOVERED);

    await user.click(screen.getByRole("button", { name: "Re-discover" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert).toHaveTextContent(/Nothing was changed/);
    expect(alert).toHaveTextContent(/the stored secret is not carried over/);
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Token URL")).toHaveValue("https://auth.example.com/token");
  });

  it("is disabled while the OAuth fields have unsaved edits", async () => {
    const user = userEvent.setup();
    routes({});
    renderSection(DISCOVERED);
    const button = screen.getByRole("button", { name: "Re-discover" });
    expect(button).toBeEnabled();

    await user.type(screen.getByLabelText("Scopes"), " files:admin");

    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription("Save or discard your changes first");
  });

  it("warns, next to the button, that a change signs every user out", () => {
    routes({});
    renderSection(DISCOVERED);
    expect(screen.getByRole("button", { name: "Re-discover" })).toHaveAccessibleDescription(
      /signs out every employee connected to this server/
    );
  });
});

describe("sign-out warning on save", () => {
  it("appears when the token URL or the client changes, not before", async () => {
    const user = userEvent.setup();
    routes({});
    renderSection(DISCOVERED);
    expect(screen.queryByText(/^Changing the scopes, issuer/)).not.toBeInTheDocument();

    await user.clear(screen.getByLabelText("Client ID"));
    expect(screen.getByText(/^Changing the scopes, issuer/)).toBeInTheDocument();
  });
});

describe("server refusals render by field", () => {
  async function saveRefused(code: string, field: string | null, message: string, server = BASE) {
    const user = userEvent.setup();
    routes({
      "PATCH /api/admin/tools/mcp-servers/srv-1": () =>
        jsonResponse({ detail: refusal(code, field, message) }, 422),
    });
    renderSection(server);
    await user.click(screen.getByRole("button", { name: "Save Auth" }));
    return screen.findByText(
      new RegExp(message.slice(0, 30).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    );
  }

  it("maps on the code's field, not the text: under the Client ID, linked by aria-describedby", async () => {
    const error = await saveRefused(
      "oauth_no_registration",
      "client_id",
      "Some wording the form never parses"
    );
    expect(error).toHaveAttribute("id", "oauth-client-id-error");
    const input = screen.getByLabelText("Client ID");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("Some wording the form never parses");
  });

  it("discovery and internal-address refusals → under the Authorize URL", async () => {
    const error = await saveRefused(
      "oauth_internal_address",
      "authorize_url",
      "OAuth discovery failed: resolves to an internal address (10.0.0.5); refused"
    );
    expect(error).toHaveAttribute("id", "oauth-authorize-url-error");
  });

  it("production https → under the field it names", async () => {
    const error = await saveRefused(
      "oauth_https_required",
      "token_url",
      "OAuth token_url must be https:// in production"
    );
    expect(error).toHaveAttribute("id", "oauth-token-url-error");
  });

  it("a secret is required → under the (masked) Client Secret, describing its group", async () => {
    const error = await saveRefused(
      "oauth_client_secret_required",
      "client_secret",
      "OAuth requires authorize_url, token_url, client_id, and client_secret",
      DISCOVERED
    );
    expect(error).toHaveAttribute("id", "oauth-client-secret-error");
    expect(screen.getByRole("group", { name: "Client Secret" })).toHaveAccessibleDescription(
      "OAuth requires authorize_url, token_url, client_id, and client_secret"
    );
  });

  it("the issuer-changed refusal on save opens the secret field and says to re-enter it", async () => {
    const error = await saveRefused(
      "oauth_issuer_changed",
      "client_id",
      "the authorization server changed to https://evil.example.net",
      DISCOVERED
    );
    expect(error).toHaveAttribute("id", "oauth-client-id-error");
    expect(error).toHaveTextContent(/the stored secret is not carried over/);
    // The masked secret is replaced by an empty input for the new server's secret.
    expect(screen.getByLabelText("Client Secret")).toHaveValue("");
    expect(screen.queryByRole("group", { name: "Client Secret" })).not.toBeInTheDocument();
  });

  it("a refusal with no field, or a plain-string one, stays a general error above the form", async () => {
    const user = userEvent.setup();
    routes({
      "PATCH /api/admin/tools/mcp-servers/srv-1": () =>
        jsonResponse(
          { detail: refusal("oauth_conflict", null, "Changed meanwhile — reload") },
          409
        ),
    });
    renderSection(BASE);
    await user.click(screen.getByRole("button", { name: "Save Auth" }));
    expect(await screen.findByText("Changed meanwhile — reload")).toBeInTheDocument();
    expect(screen.getByLabelText("Client ID")).not.toHaveAttribute("aria-invalid");
  });

  it("a plain-string refusal is shown as is", async () => {
    const user = userEvent.setup();
    routes({
      "PATCH /api/admin/tools/mcp-servers/srv-1": () =>
        jsonResponse({ detail: "Something unexpected" }, 500),
    });
    renderSection(BASE);
    await user.click(screen.getByRole("button", { name: "Save Auth" }));
    expect(await screen.findByText("Something unexpected")).toBeInTheDocument();
  });
});

describe("tags and the sign-out warning follow edits", () => {
  it("hides a field's Discovered tag once the admin edits it", async () => {
    const user = userEvent.setup();
    routes({});
    renderSection(DISCOVERED);
    expect(screen.getAllByText("Discovered")).toHaveLength(3);

    await user.type(screen.getByLabelText("Token URL"), "/v2");

    expect(screen.getAllByText("Discovered")).toHaveLength(2);
  });

  it("warns on an authorize URL change and on clearing a URL", async () => {
    const user = userEvent.setup();
    routes({});
    renderSection(DISCOVERED);

    await user.type(screen.getByLabelText("Authorize URL"), "x");
    expect(screen.getByText(/^Changing the scopes, issuer/)).toBeInTheDocument();
    await user.clear(screen.getByLabelText("Authorize URL"));
    expect(screen.getByText(/^Changing the scopes, issuer/)).toBeInTheDocument();
  });

  it("compares scopes as sets: a reordering is no change", async () => {
    const user = userEvent.setup();
    routes({});
    renderSection(DISCOVERED);

    await user.clear(screen.getByLabelText("Scopes"));
    await user.type(screen.getByLabelText("Scopes"), "files:write, files:read");

    expect(screen.queryByText(/^Changing the scopes, issuer/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Re-discover" })).toBeEnabled();
  });

  it("the masked secret is a labelled group and the copy button has a name", async () => {
    routes({});
    renderSection(DISCOVERED);
    expect(screen.getByRole("group", { name: "Client Secret" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Copy redirect URI" })).toBeInTheDocument();
  });
});
