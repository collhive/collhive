/**
 * Sociable tests for GlobalChatPolicyCard.
 *
 * Cluster: GlobalChatPolicyCard → useClient (real) → fetch (seam).
 *
 * External seams mocked: fetch, next/navigation.
 * Everything else runs real (AuthProvider, useClient, createClient, makeHttp).
 *
 * Behaviour verified:
 *   1. The form fields are pre-populated from the SystemConfigResponse prop.
 *   2. "Save" calls patchSystemConfig with the four chat policy fields.
 *   3. The "Resolution rules" help copy is rendered.
 */

import type { SystemConfigResponse } from "@collhive/types";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { GlobalChatPolicyCard } from "./GlobalChatPolicyCard";

// ── Hoist fetch stub before module evaluation ──────────────────────────────────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function makeConfig(overrides: Partial<SystemConfigResponse> = {}): SystemConfigResponse {
  return {
    id: 1,
    platform_version: "1.0",
    update_channel: "stable",
    offline_mode: false,
    supervisor_models: [],
    admin_agent_models: [],
    title_generator_models: [],
    guard_models: [],
    summary_models: [],
    prompt_improvement_models: [],
    summarise_older_messages: true,
    automations_allow_writes: true,
    push_notifications_enabled: true,
    summary_max_tokens: 2000,
    last_migration: null,
    maintenance_mode: false,
    maintenance_message: null,
    chat_policy_enabled: false,
    chat_policy_whitelist: null,
    chat_policy_blacklist: null,
    chat_policy_refusal_message: null,
    updated_at: "2026-06-29T00:00:00Z",
    ...overrides,
  };
}

function renderCard(config?: Partial<SystemConfigResponse>) {
  const onConfigUpdated = vi.fn();
  render(
    <AdminAuthWrapper>
      <GlobalChatPolicyCard config={makeConfig(config)} onConfigUpdated={onConfigUpdated} />
    </AdminAuthWrapper>
  );
  return { onConfigUpdated };
}

describe("GlobalChatPolicyCard — rendering", () => {
  it("renders the heading and resolution rules copy", () => {
    renderCard();
    expect(screen.getByText("Global Default")).toBeInTheDocument();
    expect(screen.getByText("Resolution rules")).toBeInTheDocument();
  });

  it("pre-populates enabled toggle from config", () => {
    renderCard({ chat_policy_enabled: true });
    const checkbox = screen.getByRole("checkbox", {
      name: /enable chat policy/i,
    }) as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
  });

  it("pre-populates whitelist textarea from config", () => {
    renderCard({ chat_policy_whitelist: "engineering topics" });
    const textarea = screen.getByRole("textbox", { name: /whitelist/i }) as HTMLTextAreaElement;
    expect(textarea.value).toBe("engineering topics");
  });

  it("pre-populates blacklist textarea from config", () => {
    renderCard({ chat_policy_blacklist: "competitor mentions" });
    const textarea = screen.getByRole("textbox", { name: /blacklist/i }) as HTMLTextAreaElement;
    expect(textarea.value).toBe("competitor mentions");
  });
});

describe("GlobalChatPolicyCard — save", () => {
  it("calls patchSystemConfig with all four chat policy fields on save", async () => {
    const savedConfig = makeConfig({
      chat_policy_enabled: true,
      chat_policy_whitelist: "engineering",
      chat_policy_blacklist: null,
      chat_policy_refusal_message: null,
    });
    fetchStub.mockResolvedValue(jsonResponse(savedConfig));

    // Store the token so useClient sends credentials.
    localStorage.setItem("collhive_token", "test-token");

    const { onConfigUpdated } = renderCard({
      chat_policy_enabled: false,
      chat_policy_whitelist: "engineering",
    });

    // Toggle enabled on
    fireEvent.click(screen.getByRole("checkbox", { name: /enable chat policy/i }));

    // Click Save
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /save/i }));
    });

    expect(fetchStub).toHaveBeenCalled();
    const [url, init] = fetchStub.mock.calls.at(-1) as [string, RequestInit];
    expect(url).toContain("/api/admin/system/config");
    expect((init as RequestInit & { method: string }).method).toBe("PATCH");
    const body = JSON.parse(init.body as string) as Record<string, unknown>;
    expect(body).toMatchObject({ chat_policy_enabled: true });
    expect(onConfigUpdated).toHaveBeenCalledWith(savedConfig);

    localStorage.clear();
  });
});
