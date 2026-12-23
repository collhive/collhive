/**
 * Sociable tests for OperationTestPanel — `OperationTestModal`'s
 * replacement: the SAME parameters/result body, now
 * plain content shared by `OperationEditor`'s inline "Test" InlinePanel
 * and the MCP Servers row-level "Test operation" panel
 * (`WrapperOperationTestPanel`), instead of a `ConfirmModal`. Restored
 * (deleted, not moved, in this change's first
 * pass) — mirrors `OperationTestModal.test.tsx`'s not-connected/fallback
 * coverage.
 *
 * Cluster: OperationTestPanel → useClient (real) → @collhive/api-client
 * (real, incl. ApiError) → fetch (seam).
 * External seams mocked: fetch, next/navigation.
 */
import type { WrapperOperation } from "@collhive/types";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { OperationTestPanel } from "./OperationTestPanel";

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
    statusText: status === 412 ? "Precondition Failed" : "OK",
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

const operation: WrapperOperation = {
  name: "list-items",
  description: "List items",
  method: "GET",
  path: "/items",
  parameters: [],
  response_shape: null,
  enabled: true,
};

function renderPanel(onTestComplete = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <OperationTestPanel
        wrapperId="wrapper-1"
        operation={operation}
        onTestComplete={onTestComplete}
      />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

describe("OperationTestPanel — not-connected (412) state", () => {
  it("shows the not-connected explanation and no dead 'Go to Connections' link", async () => {
    // Backend's real 412 shape (backend/services/api_wrappers.py::test_wrapper_operation):
    // {"detail": {"error": "not_connected", "wrapper_name": "Acme API"}}.
    fetchStub.mockResolvedValue(
      jsonResponse({ detail: { error: "not_connected", wrapper_name: "Acme API" } }, 412)
    );

    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /run test/i }));

    await waitFor(() => {
      expect(screen.getByText("Not connected to Acme API")).toBeInTheDocument();
    });
    expect(
      screen.getByText("You need to connect your account before testing this operation.")
    ).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("falls back to a generic message for a non-not_connected error — the 412 cast that was untested", async () => {
    fetchStub.mockResolvedValue(jsonResponse({ detail: "Wrapper not found" }, 404));

    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /run test/i }));

    await waitFor(() => {
      expect(screen.getByText(/Wrapper not found/)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Not connected to/)).not.toBeInTheDocument();
  });

  it("a 412 with a non-not_connected error field also falls back to the generic message", async () => {
    fetchStub.mockResolvedValue(
      jsonResponse({ detail: { error: "some_other_error", wrapper_name: "Acme API" } }, 412)
    );

    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /run test/i }));

    await waitFor(() => {
      expect(screen.queryByText(/Not connected to/)).not.toBeInTheDocument();
    });
  });
});

describe("OperationTestPanel — successful run", () => {
  it("renders the SUCCESS result with latency and calls onTestComplete", async () => {
    const onTestComplete = vi.fn();
    fetchStub.mockResolvedValue(
      jsonResponse({
        status: "success",
        tested_at: "2026-09-14T00:00:00Z",
        latency_ms: 42,
        response_preview: '{"ok":true}',
        truncated: false,
      })
    );

    renderPanel(onTestComplete);
    fireEvent.click(screen.getByRole("button", { name: /run test/i }));

    expect(await screen.findByText(/SUCCESS \(42ms\)/)).toBeInTheDocument();
    expect(screen.getByText('{"ok":true}')).toBeInTheDocument();
    await waitFor(() => expect(onTestComplete).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: "Test again" })).toBeInTheDocument();
  });
});

describe("OperationTestPanel — key refusals (412)", () => {
  it.each([
    [
      "needs_key",
      "You have no API key stored for 'Acme API'. Enter yours in the employee web app.",
    ],
    ["key_no_place", "'Acme API' uses an API key but cannot send it. Set a header."],
  ])("shows the sentence of a %s refusal, not an object", async (error, message) => {
    fetchStub.mockResolvedValue(
      jsonResponse({ detail: { error, wrapper_name: "Acme API", message } }, 412)
    );

    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /run test/i }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText(/object Object/)).toBeNull();
  });
});
