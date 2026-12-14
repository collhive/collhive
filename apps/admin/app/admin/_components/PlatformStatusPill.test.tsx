/**
 * The platform status pill follows `GET /api/health`; a
 * failing `chat_runner` check (no runner alive, or a stalled queue) shows it
 * degraded and names that check.
 *
 * Cluster: PlatformStatusPill → useClient (real) → fetch (seam).
 */
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { PlatformStatusPill } from "./PlatformStatusPill";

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

function health(status: "ok" | "degraded", checks: Record<string, "ok" | "down">) {
  fetchStub.mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify({ status, checks }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    )
  );
}

function renderPill() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <PlatformStatusPill />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("PlatformStatusPill", () => {
  it("is operational when every check is ok", async () => {
    health("ok", { database: "ok", bus: "ok", chat_runner: "ok" });
    renderPill();
    expect(await screen.findByText("Platform is operational")).toBeTruthy();
  });

  it("is degraded and names chat_runner when no chat runner is alive", async () => {
    health("degraded", { database: "ok", bus: "ok", chat_runner: "down" });
    renderPill();
    const label = await screen.findByText(/^Degraded — chat_runner/);
    expect(label.textContent).toContain("no chat runner is alive");
  });

  it("still names an unreachable subsystem for the other checks", async () => {
    health("degraded", { database: "down", bus: "ok", chat_runner: "ok" });
    renderPill();
    expect(await screen.findByText("Degraded — database unreachable")).toBeTruthy();
  });
});
