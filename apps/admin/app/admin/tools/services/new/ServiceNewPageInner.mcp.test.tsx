/**
 * Sociable tests for `/admin/tools/services/new` when the service runs an existing stdio MCP
 * server: the type is offered, its starter is a working launch spec, the
 * code card becomes the launch spec, and a refusal of the spec lands under it.
 *
 * Cluster: ServiceNewPageInner -> ServiceCodeEditor / SegmentedControl / StickySaveBar ->
 * useClient (real) -> fetch (seam). External seams mocked: fetch, next/navigation.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { STARTER_SOURCE } from "@/lib/services";
import { BASE, calls, jsonResponse, mcpService, routeFetch } from "../testSupport";
import { ServiceNewPageInner } from "./ServiceNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  usePathname: () => "/admin/tools/services/new",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ServiceNewPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("ServiceNewPageInner for an existing MCP server", () => {
  it("offers the type, fills a working launch spec and says what it is", async () => {
    const user = userEvent.setup();
    renderPage();
    for (const name of ["Python", "Node.js", "Existing MCP server (stdio)"]) {
      expect(screen.getByRole("radio", { name })).toBeInTheDocument();
    }
    await user.click(screen.getByRole("radio", { name: "Existing MCP server (stdio)" }));
    expect(screen.getByLabelText("Launch spec (YAML)")).toHaveValue(STARTER_SOURCE.stdio_mcp);
    expect(STARTER_SOURCE.stdio_mcp).toContain('package: "mcp-server-time==2026.10.28"');
    expect(screen.getByText("Launch spec")).toBeInTheDocument();
    expect(screen.getByText(/package \(one exact version/)).toBeInTheDocument();
  });

  it("keeps a spec the admin wrote when the type changes", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("radio", { name: "Existing MCP server (stdio)" }));
    const spec = screen.getByLabelText("Launch spec (YAML)");
    await user.clear(spec);
    await user.type(spec, "package: mine");
    await user.click(screen.getByRole("radio", { name: "Python" }));
    expect(screen.getByLabelText("Code")).toHaveValue("package: mine");
  });

  it("creates the service with the type and the spec, then opens it", async () => {
    routeFetch(fetchStub, { [`POST ${BASE}`]: () => jsonResponse(mcpService(), 201) });
    const user = userEvent.setup();
    renderPage();
    await user.type(screen.getByLabelText("Name"), "Time server");
    await user.click(screen.getByRole("radio", { name: "Existing MCP server (stdio)" }));
    await user.click(screen.getByRole("button", { name: "Create service" }));
    await waitFor(() => expect(calls(fetchStub, "POST", BASE)).toHaveLength(1));
    expect(calls(fetchStub, "POST", BASE)[0].body).toEqual({
      display_name: "Time server",
      runtime: "stdio_mcp",
      source: STARTER_SOURCE.stdio_mcp,
    });
    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/tools/services/svc-1"));
  });

  it("shows a refusal of the spec under it", async () => {
    routeFetch(fetchStub, {
      [`POST ${BASE}`]: () =>
        jsonResponse(
          {
            detail: {
              code: "launch_package_not_pinned",
              field: "source.package",
              message: "The package must be pinned to one exact version.",
            },
          },
          422
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await user.type(screen.getByLabelText("Name"), "Time server");
    await user.click(screen.getByRole("radio", { name: "Existing MCP server (stdio)" }));
    await user.click(screen.getByRole("button", { name: "Create service" }));
    expect(
      await screen.findByText("The package must be pinned to one exact version.")
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Launch spec (YAML)")).toHaveAttribute("aria-invalid", "true");
  });
});
