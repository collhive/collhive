/**
 * Sociable tests for the blueprint-create route page (replaces `NewBlueprintModal`'s form dialog). Exactly one field, Name —
 * mirrors the deleted modal's own copy and create-shell-then-composer flow.
 */

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import BlueprintNewPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: routerPush }) }));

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
      <BlueprintNewPage />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

describe("BlueprintNewPage", () => {
  it("shows an inline error and does not submit when the name is blank", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    expect(await screen.findByText(/Name is required/i)).toBeTruthy();
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("submits and navigates straight into the composer on success", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (
        typeof url === "string" &&
        url.includes("/api/admin/automation-blueprints") &&
        init?.method === "POST"
      ) {
        return Promise.resolve(jsonResponse({ id: "bp-new", display_name: "Weekly Report" }, 201));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();

    await userEvent.type(screen.getByLabelText("Name"), "Weekly Report");
    await userEvent.click(screen.getByRole("button", { name: "Create" }));

    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/automations/workflows/bp-new")
    );
  });

  it("Cancel navigates back to the blueprint list without submitting", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/workflows");
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it("sends the name only — no persona switch on the form", async () => {
    const bodies: unknown[] = [];
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/automation-blueprints") && init?.method === "POST") {
        bodies.push(JSON.parse(init.body as string));
        return Promise.resolve(jsonResponse({ id: "bp-new", display_name: "X" }, 201));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    expect(screen.queryByRole("switch")).toBeNull();

    await userEvent.type(screen.getByLabelText("Name"), "With tools");
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    await vi.waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({ display_name: "With tools" });
  });
});
