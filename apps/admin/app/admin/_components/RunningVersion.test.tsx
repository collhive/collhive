/**
 * The running-version line on Overview (first slice): the release
 * form, the unreleased form with optional commit and build time, the
 * environment pill outside production, and nothing while loading or on failure.
 *
 * Cluster: RunningVersion → useClient (real) → fetch (seam).
 */
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { RunningVersion } from "./RunningVersion";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SHA = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b";

function version(body: Record<string, unknown> | "fail") {
  fetchStub.mockImplementation(() =>
    Promise.resolve(
      body === "fail"
        ? new Response("{}", { status: 500, headers: { "Content-Type": "application/json" } })
        : new Response(JSON.stringify(body), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
    )
  );
}

function renderLine() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <RunningVersion />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("RunningVersion", () => {
  it("shows a release with a 12-character commit, the build date and no environment in production", async () => {
    version({
      version: "0.0.1",
      commit: SHA,
      built_at: "2026-11-02T12:00:00Z",
      environment: "production",
    });
    renderLine();
    const line = await screen.findByTestId("overview-version");
    expect(line.textContent).toContain("CollHive 0.0.1");
    expect(line.textContent).toContain("commit 1a2b3c4d5e6f");
    expect(line.textContent).not.toContain(SHA);
    expect(line.textContent).toMatch(/built 2 Nov 2026/);
    expect(screen.getByText("1a2b3c4d5e6f").getAttribute("title")).toBe(SHA);
    expect(screen.getByText(/2 Nov 2026/).getAttribute("title")).toContain("12:00");
    expect(screen.getByText(/2 Nov 2026/).getAttribute("title")).toContain("UTC");
    expect(line.textContent).not.toContain("production");
  });

  it("shows an unreleased build with its commit and build time", async () => {
    version({
      version: null,
      commit: SHA,
      built_at: "2026-11-02T12:00:00Z",
      environment: "production",
    });
    renderLine();
    const line = await screen.findByTestId("overview-version");
    expect(line.textContent).toContain("CollHive · unreleased build");
    expect(line.textContent).toContain("commit 1a2b3c4d5e6f");
    expect(line.textContent).toContain("built 2 Nov 2026");
  });

  it("shows an unreleased build with neither commit nor build time", async () => {
    version({ version: null, commit: null, built_at: null, environment: "production" });
    renderLine();
    const line = await screen.findByTestId("overview-version");
    expect(line.textContent).toBe("CollHive · unreleased build");
  });

  it("shows the environment as a pill outside production", async () => {
    version({ version: "0.0.1", commit: null, built_at: null, environment: "staging" });
    renderLine();
    await screen.findByTestId("overview-version");
    expect(screen.getByText("staging")).toBeTruthy();
  });

  it.each([
    "prod",
    "PRODUCTION",
    "Prod",
  ])("shows no environment pill for %s", async (environment) => {
    version({ version: "0.0.1", commit: null, built_at: null, environment });
    renderLine();
    const line = await screen.findByTestId("overview-version");
    expect(line.textContent).toBe("CollHive 0.0.1");
  });

  it("shows nothing while loading and nothing when the call fails", async () => {
    version("fail");
    renderLine();
    expect(screen.queryByTestId("overview-version")).toBeNull();
    await vi.waitFor(() => expect(fetchStub).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId("overview-version")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
