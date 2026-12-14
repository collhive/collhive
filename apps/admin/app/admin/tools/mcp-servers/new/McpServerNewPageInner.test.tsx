/**
 * Sociable tests for McpServerNewPageInner — `/admin/tools/mcp-servers/new`
 * (replaces `AddServerModal` + `AddServerKindPicker`).
 * Restored — this route had no unit test at
 * all in the change's first pass.
 *
 * Cluster: McpServerNewPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Native MCP is the default-selected kind; its form + the "After
 *      you register" card render.
 *   2. Switching to Local/API Wrapper swaps the form; the embedded
 *      WrapperCreateView drops its own top Cancel/API-Wrapper bar
 *      but keeps its picker footer.
 *   3. Creating a native server redirects to /admin/tools/mcp-servers?server=<id>.
 *   4. Creating a local server redirects the same way, with the LOCAL
 *      server's own id.
 *   5. The save bar's note is always visible.
 *   6. The native form has no auth control and its create request carries
 *      no `auth_type` — authentication is set on the Edit panel the
 *      redirect opens; the After-you-register card says so.
 *   7. While local servers are parked (`local_mcp_servers` false), there is
 *      no Local card and the header does not mention local processes.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { McpServerNewPageInner } from "./McpServerNewPageInner";

// The features call (`GET /api/admin/system/features`) is answered here, apart
// from the queued responses each test sets on fetchStub, so it never takes one.
const features = vi.hoisted(() => ({ local_mcp_servers: true }));
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).includes("/api/admin/system/features")
      ? Promise.resolve(
          new Response(JSON.stringify(features), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        )
      : stub(input, init)
  );
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <McpServerNewPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  features.local_mcp_servers = true;
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("McpServerNewPageInner", () => {
  it("Native MCP is selected by default, with its form and the After-you-register card", () => {
    renderPage();
    expect(screen.getByLabelText("Name")).toBeInTheDocument();
    expect(screen.getByLabelText("Base URL")).toBeInTheDocument();
    expect(screen.getByText("After you register")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Register/ })).toBeInTheDocument();
  });

  it("the native form has no Auth Type control; the After-you-register card points at the Edit panel", () => {
    renderPage();
    expect(screen.queryByLabelText(/Auth Type/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.getByText("Set up authentication next")).toBeInTheDocument();
    expect(screen.getByText(/Edit panel.*Static API Key or OAuth 2\.0/)).toBeInTheDocument();
    expect(screen.queryByText("Auth stays changeable")).not.toBeInTheDocument();
  });

  it("the design's save-bar note is always visible", () => {
    renderPage();
    expect(screen.getByText("Nothing is created until you press Register.")).toBeInTheDocument();
  });

  it("switching to Local swaps the form to LocalServerForm's own fields", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /^Local/ }));

    expect(screen.getByLabelText("Command")).toBeInTheDocument();
    expect(screen.getByLabelText("Name")).toBeInTheDocument();
    expect(screen.queryByLabelText("Base URL")).not.toBeInTheDocument();
  });

  it("switching to API Wrapper embeds WrapperCreateView WITHOUT its own top Cancel/API-Wrapper bar but keeps its picker footer", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("button", { name: /^API Wrapper/ }));

    expect(screen.getByText("Add API Wrapper")).toBeInTheDocument();
    // The picker's OWN footer Continue/Cancel survive...
    expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
    // ...but the embedded top bar's OWN "API Wrapper" label + its
    // separate Cancel are gone — only ONE Cancel on screen now (the
    // picker footer's), not two.
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
    expect(screen.queryByLabelText("Back to wrapper type picker")).not.toBeInTheDocument();
  });

  it("creating a native server redirects to /admin/tools/mcp-servers?server=<id>", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(
      jsonResponse({
        id: "mcp-new-1",
        display_name: "Jira",
        base_url: "https://mcp.example.com",
        kind: "native_mcp",
        auth_type: null,
        enabled: true,
        manifest_refreshed_at: null,
        created_at: "2026-01-01T00:00:00Z",
      })
    );
    renderPage();

    await user.type(screen.getByLabelText("Name"), "Jira");
    await user.type(screen.getByLabelText("Base URL"), "https://mcp.example.com");
    await user.click(screen.getByRole("button", { name: /Register/ }));

    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers?server=mcp-new-1")
    );
    // The create request carries Name/Base URL only — no
    // auth_type key at all, so the server starts with none.
    const [url, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(/\/api\/admin\/tools\/mcp-servers$/);
    expect(init.method).toBe("POST");
    const body = JSON.parse(String(init.body));
    expect(body).toEqual({ display_name: "Jira", base_url: "https://mcp.example.com" });
    expect(body).not.toHaveProperty("auth_type");
  });

  it("creating a local server redirects with the LOCAL server's own id", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(
      jsonResponse({
        id: "local-new-1",
        mcp_server_id: "local-new-1",
        display_name: "My Local",
        command: "npx",
        args: [],
        env: null,
        declared_manifest: {},
        enabled: true,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      })
    );
    renderPage();

    await user.click(await screen.findByRole("button", { name: /^Local/ }));
    await user.type(screen.getByLabelText("Name"), "My Local");
    await user.type(screen.getByLabelText("Command"), "npx");
    await user.click(screen.getByRole("button", { name: /Register/ }));

    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers?server=local-new-1")
    );
  });

  it("Cancel on the native form navigates back to /admin/tools/mcp-servers without creating anything", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers");
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("while local servers are parked, there is no Local card", async () => {
    features.local_mcp_servers = false;
    renderPage();
    // The other kinds are there once the page has settled.
    expect(await screen.findByRole("button", { name: /^API Wrapper/ })).toBeInTheDocument();
    await screen.findByText("Connect a new MCP server or API wrapper.");
    expect(screen.queryByRole("button", { name: /^Local/ })).not.toBeInTheDocument();
  });
});
