/**
 * Sociable tests for the dashboard's "Chat runners" panel.
 *
 * Cluster: ChatRunnersPanel → useClient (real) → fetch (seam).
 * External seam mocked: fetch (URL-routed).
 */
import type { ChatRunnersOverview } from "@collhive/types";
import { render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ageLabel, ChatRunnersPanel } from "./ChatRunnersPanel";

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

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function overview(overrides: Partial<ChatRunnersOverview> = {}): ChatRunnersOverview {
  return {
    runners: [],
    alive_runners: 0,
    slots_in_use: 0,
    capacity: 0,
    running_turns: 0,
    queued_turns: 0,
    oldest_wait_seconds: null,
    stalled: false,
    healthy: false,
    queued: [],
    ...overrides,
  };
}

function runner(overrides: Partial<ChatRunnersOverview["runners"][number]> = {}) {
  return {
    id: "r-1",
    label: "chat-runner-1:41",
    started_at: "2026-10-23T10:00:00Z",
    last_beat_at: "2026-10-23T10:05:00Z",
    seconds_since_beat: 2,
    slots_in_use: 5,
    cap: 32,
    alive: true,
    ...overrides,
  };
}

function serve(data: ChatRunnersOverview | number) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string" && url.includes("/api/admin/chat-runners")) {
      return Promise.resolve(
        typeof data === "number" ? jsonResponse({ detail: "x" }, data) : jsonResponse(data)
      );
    }
    return Promise.resolve(jsonResponse([]));
  });
}

function renderPanel() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ChatRunnersPanel />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("ChatRunnersPanel", () => {
  it("lists each runner with its slots in use out of its cap and its last beat", async () => {
    serve(
      overview({
        runners: [
          runner(),
          runner({ id: "r-2", label: "chat-runner-2:7", slots_in_use: 0, cap: 16 }),
        ],
        alive_runners: 2,
        slots_in_use: 5,
        capacity: 48,
        running_turns: 5,
        healthy: true,
      })
    );
    renderPanel();
    const rows = await screen.findAllByTestId("chat-runner-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("chat-runner-1:41")).toBeTruthy();
    expect(within(rows[0]).getByText("5 / 32")).toBeTruthy();
    expect(within(rows[0]).getByText("just now")).toBeTruthy();
    expect(within(rows[1]).getByText("0 / 16")).toBeTruthy();
    expect(screen.getByTestId("chat-runners-summary")).toHaveTextContent("5/48 slots · 0 queued");
    expect(screen.queryByTestId("chat-runners-none")).toBeNull();
  });

  it("says prompts are waiting when no runner is alive", async () => {
    serve(overview({ queued_turns: 3, oldest_wait_seconds: 130, stalled: true }));
    renderPanel();
    const warning = await screen.findByTestId("chat-runners-none");
    expect(warning).toHaveTextContent("No chat runner is running — prompts are waiting");
    expect(warning.getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("chat-runners-queue")).toHaveTextContent("3 queued");
  });

  it("a runner that stopped beating is listed but does not count as alive", async () => {
    serve(
      overview({
        runners: [runner({ alive: false, seconds_since_beat: 300 })],
        queued_turns: 1,
        oldest_wait_seconds: 20,
      })
    );
    renderPanel();
    await screen.findByTestId("chat-runner-row");
    expect(screen.getByText("stopped beating")).toBeTruthy();
    expect(screen.getByText("5 min ago")).toBeTruthy();
    expect(screen.getByTestId("chat-runners-none")).toBeTruthy();
  });

  it("shows the queued turns and the age of the oldest, flagging a stalled queue", async () => {
    serve(
      overview({
        runners: [runner()],
        alive_runners: 1,
        slots_in_use: 32,
        capacity: 32,
        running_turns: 32,
        queued_turns: 4,
        oldest_wait_seconds: 75,
        stalled: true,
      })
    );
    renderPanel();
    const queue = await screen.findByTestId("chat-runners-queue");
    expect(queue).toHaveTextContent("32 running");
    expect(queue).toHaveTextContent("4 queued");
    await waitFor(() =>
      expect(screen.getByTestId("chat-runners-oldest")).toHaveTextContent("oldest has waited 75 s")
    );
    expect(screen.getByText("stalled")).toBeTruthy();
  });

  it("an empty queue shows no wait", async () => {
    serve(overview({ runners: [runner()], alive_runners: 1, capacity: 32, healthy: true }));
    renderPanel();
    await screen.findByTestId("chat-runner-row");
    expect(screen.queryByTestId("chat-runners-oldest")).toBeNull();
    expect(screen.queryByText("stalled")).toBeNull();
  });

  it("says so when the runners cannot be read", async () => {
    serve(500);
    renderPanel();
    expect(await screen.findByText("Could not read the chat runners.")).toBeTruthy();
  });

  it("formats ages", () => {
    expect(ageLabel(0)).toBe("just now");
    expect(ageLabel(12)).toBe("12 s ago");
    expect(ageLabel(200)).toBe("3 min ago");
  });
});
