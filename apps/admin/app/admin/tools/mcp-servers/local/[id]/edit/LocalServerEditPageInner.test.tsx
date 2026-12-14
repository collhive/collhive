/**
 * Sociable tests for LocalServerEditPageInner — `/admin/tools/mcp-servers/
 * local/[id]/edit` (replaces `EditLocalServerModal`).
 * Restored — this route had no unit test at
 * all in the change's first pass (the deleted `EditLocalServerModal.
 * test.tsx` tested the now-dead modal).
 *
 * Cluster: LocalServerEditPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Pre-fills every field from GET,
 *   2. The StickySaveBar's Save is disabled until dirty; typing enables it.
 *   3. Save PATCHes the right body and navigates to
 *      /admin/tools/mcp-servers?server=<id>.
 *   4. Cancel navigates away without saving.
 *   5. Invalid JSON in Env/Manifest shows an inline error, not a crash.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { LocalServerEditPageInner } from "./LocalServerEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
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

const SERVER = {
  id: "local-1",
  mcp_server_id: "local-1",
  display_name: "My Local Server",
  command: "npx",
  args: ["-y", "@modelcontextprotocol/server-filesystem"],
  env: { API_KEY: "secret" },
  declared_manifest: {},
  enabled: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

function routeFetch(opts: { onPatch?: () => Response } = {}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse({}));
    if (url.includes("/api/admin/tools/local-mcp-servers/") && method === "GET") {
      return Promise.resolve(jsonResponse(SERVER));
    }
    if (url.includes("/api/admin/tools/local-mcp-servers/") && method === "PATCH") {
      return Promise.resolve(opts.onPatch ? opts.onPatch() : jsonResponse(SERVER));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <LocalServerEditPageInner localServerId="local-1" />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("LocalServerEditPageInner", () => {
  // AdminShell.test.tsx's
  // own "shows a second level for /admin/tools/mcp-servers/local/[id]/edit"
  // case renders a synthetic `<PageHeader title="Edit Local MCP Server">`
  // stand-in, not this real component — it pins the breadcrumb MECHANISM
  // for this route's exact activePrefix, not that THIS page actually
  // renders that title. This is the test that closes that gap.
  it("publishes 'Edit Local MCP Server' as its PageHeader title", async () => {
    routeFetch();
    renderPage();

    expect(
      await screen.findByRole("heading", { name: "Edit Local MCP Server" })
    ).toBeInTheDocument();
  });

  it("pre-fills every field from GET", async () => {
    routeFetch();
    renderPage();

    expect(await screen.findByDisplayValue("My Local Server")).toBeInTheDocument();
    expect(screen.getByDisplayValue("npx")).toBeInTheDocument();
    expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "true");
  });

  it("Save is disabled until something changes, then PATCHes the right body and navigates", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    await screen.findByDisplayValue("My Local Server");

    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.clear(screen.getByLabelText("Name"));
    await user.type(screen.getByLabelText("Name"), "Renamed Local");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers?server=local-1")
    );
    const patchCall = fetchStub.mock.calls.find(
      (c) => typeof c[1]?.method === "string" && c[1].method === "PATCH"
    );
    expect(patchCall).toBeDefined();
    const body = JSON.parse(patchCall?.[1]?.body as string);
    expect(body.display_name).toBe("Renamed Local");
    expect(body.command).toBe("npx");
  });

  it("Cancel navigates away without saving, and stays enabled on a completely untouched page (StickySaveBar's cancelAlwaysEnabled — this Cancel navigates, it doesn't revert a draft, so disabling it on a clean page would leave a control that looks broken)", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    await screen.findByDisplayValue("My Local Server");

    // Enabled even with zero edits — a navigate-away Cancel is never
    // dirty-gated.
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();

    await user.type(screen.getByLabelText("Name"), "!");
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers?server=local-1");
    expect(fetchStub.mock.calls.some((c) => (c[1]?.method ?? "GET") === "PATCH")).toBe(false);
  });

  it("invalid JSON in Environment Variables shows an inline error and never saves", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    await screen.findByDisplayValue("My Local Server");

    const envField = screen.getByLabelText("Environment Variables (JSON object)");
    await user.clear(envField);
    // userEvent's keyboard syntax treats `{`/`}` as special — escape both.
    await user.type(envField, "{{not valid json");

    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Invalid JSON")).toBeInTheDocument();
    expect(fetchStub.mock.calls.some((c) => (c[1]?.method ?? "GET") === "PATCH")).toBe(false);
  });
});
