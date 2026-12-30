/**
 * Sociable tests for SystemPage — agent navigation refresh.
 *
 * External seams mocked: fetch, next/navigation.
 * Everything else runs real (AuthProvider, useClient, createClient).
 */

import type { SystemConfigResponse, TenantConfigAdminResponse } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import SystemPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// Stable router across renders — the real hook is referentially stable, and
// useClient's memo depends on `router`, so a fresh object per call would
// churn the client and re-fetch on every render.
const nav = vi.hoisted(() => ({
  router: { push: vi.fn(), replace: vi.fn() },
  query: "",
}));
vi.mock("next/navigation", () => ({
  useRouter: () => nav.router,
  usePathname: () => "/admin/system",
  useSearchParams: () => new URLSearchParams(nav.query),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeSystemConfig(overrides: Partial<SystemConfigResponse> = {}): SystemConfigResponse {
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
    last_migration: null,
    maintenance_mode: false,
    maintenance_message: null,
    chat_policy_enabled: false,
    chat_policy_whitelist: null,
    chat_policy_blacklist: null,
    chat_policy_refusal_message: null,
    tool_error_policy: "retry_read_only",
    ask_before_tool: "write_tools",
    environment_max_sandboxes_total: 20,
    chat_user_running_turns_limit: 5,
    chat_max_personas_per_turn: 3,
    history_max_tokens: 16000,
    summarise_older_messages: true,
    automations_allow_writes: true,
    push_notifications_enabled: true,
    summary_max_tokens: 2000,
    updated_at: "2026-06-29T00:00:00Z",
    ...overrides,
  };
}

function makeTenantConfig(
  overrides: Partial<TenantConfigAdminResponse> = {}
): TenantConfigAdminResponse {
  return {
    id: "tenant-1",
    tenant_name: "Acme",
    app_display_name: "Acme Assistant",
    logo_url: null,
    primary_color: "#C8AB6B",
    welcome_message: null,
    support_email: null,
    min_app_version: null,
    min_version_updated_at: null,
    detailed_view_mode: "default_off",
    updated_at: "2026-06-01T00:00:00Z",
    public_url: "https://collhive.example.com",
    frontend_url: null,
    conversation_retention_days: null,
    oidc_issuer: null,
    oidc_client_id: null,
    oidc_scopes: null,
    oidc_audience: null,
    auth_sources: "local",
    ...overrides,
  };
}

function routeFetch(opts: { system: SystemConfigResponse; tenant: TenantConfigAdminResponse }) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string") {
      if (url.includes("/api/admin/system/config"))
        return Promise.resolve(jsonResponse(opts.system));
      if (url.includes("/api/admin/tenant/config"))
        return Promise.resolve(jsonResponse(opts.tenant));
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
      <SystemPage />
    </Wrapper>
  );
}

beforeEach(() => {
  nav.query = "";
  nav.router.replace.mockReset();
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
});

describe("SystemPage — form population", () => {
  it("populates the Update Channel field from the fetched config", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("stable");
  });
});

describe("SystemPage — agent navigation refresh", () => {
  it("reloads the draft when the assistant navigates to this route", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);

    routeFetch({
      system: makeSystemConfig({ update_channel: "beta" }),
      tenant: makeTenantConfig(),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    await vi.waitFor(async () => {
      expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("beta");
    });
  });

  it("ignores a navigation to a different route", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);

    routeFetch({
      system: makeSystemConfig({ update_channel: "beta" }),
      tenant: makeTenantConfig(),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/branding" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("stable");
  });
});

// ── a dirty draft must survive a same-route reload ────────
//
// `load()` used to unconditionally re-derive both drafts from the server on
// every reload — including a reload triggered by the read-only, non-confirm-
// gated `navigate` tool ("open the system page") — silently discarding an
// admin's in-progress edits. Decision: reset a draft only when it is
// pristine (deep-equals the last-loaded server value); a dirty draft is left
// alone and only its "last loaded" baseline is refreshed.

describe("SystemPage — dirty draft survives a same-route reload", () => {
  it("keeps an edited Platform-tab field (system draft) after a navigate reload", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    const select = await screen.findByLabelText(/Update Channel/i);
    expect(select).toHaveValue("stable");

    // Admin edits the field but hasn't saved yet.
    fireEvent.change(select, { target: { value: "beta" } });
    expect(select).toHaveValue("beta");

    // Server-side value is unchanged ("stable") — a reload must NOT clobber
    // the admin's unsaved "beta" selection.
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("beta");
  });

  it("keeps an edited Identity & SSO field (tenant draft) after an update_system_config navigate reload", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig({ oidc_client_id: null }),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);

    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    const clientIdInput = await screen.findByLabelText(/Client ID/i);

    // Admin edits the tenant-config field but hasn't saved yet.
    fireEvent.change(clientIdInput, { target: { value: "my-unsaved-client-id" } });
    expect(clientIdInput).toHaveValue("my-unsaved-client-id");

    // Simulate the assistant's update_system_config tool: only system_config
    // changed server-side (update_channel), tenant_config is unchanged. This
    // reload must not reset the dirty tenant draft.
    routeFetch({
      system: makeSystemConfig({ update_channel: "beta" }),
      tenant: makeTenantConfig({ oidc_client_id: null }),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    // The dirty tenant draft (Client ID, still visible on the Identity & SSO
    // tab) must survive the reload untouched.
    await new Promise((r) => setTimeout(r, 20));
    expect(await screen.findByLabelText(/Client ID/i)).toHaveValue("my-unsaved-client-id");

    // The pristine system draft DOES refresh (unaffected by this fix) —
    // switch back to the Platform tab to observe it.
    fireEvent.click(screen.getByRole("button", { name: /^Platform$/i }));
    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("beta");
  });
});

// ── a successful Save must not permanently
// disable the assistant reload on this page ─────────────────────────────
//
// None of the three savers (`saveSystemConfig`, `saveTenantConfig`,
// `saveChatDataTab`) advanced the last-loaded baseline after a successful
// PATCH. The draft then held the newly-saved values, which never again
// matched that stale baseline — so `pristine` was `false` forever, and
// every later same-route reload (including a legitimate assistant edit)
// was silently skipped. Fix: each saver now advances both the baseline and
// the draft mirror to what the PATCH actually persisted.

describe("SystemPage — pristine baseline advances after a successful save", () => {
  it("after a successful save, a later assistant navigate still refreshes the form (Platform tab)", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          if (init?.method === "PATCH") {
            return Promise.resolve(jsonResponse(makeSystemConfig({ update_channel: "beta" })));
          }
          return Promise.resolve(jsonResponse(makeSystemConfig({ update_channel: "stable" })));
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig()));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    const select = await screen.findByLabelText(/Update Channel/i);
    expect(select).toHaveValue("stable");

    fireEvent.change(select, { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // A later navigate carries a genuinely different server value. Before
    // the fix this reload was silently skipped because the draft never
    // became pristine again.
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("stable");
  });

  it("after a successful save, a later assistant navigate still refreshes the form (Identity & SSO tab)", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          return Promise.resolve(jsonResponse(makeSystemConfig()));
        }
        if (url.includes("/api/admin/tenant/config")) {
          if (init?.method === "PATCH") {
            return Promise.resolve(
              jsonResponse(makeTenantConfig({ oidc_client_id: "saved-client-id" }))
            );
          }
          return Promise.resolve(jsonResponse(makeTenantConfig({ oidc_client_id: null })));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    const clientIdInput = await screen.findByLabelText(/Client ID/i);
    expect(clientIdInput).toHaveValue("");

    fireEvent.change(clientIdInput, { target: { value: "saved-client-id" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // A later navigate carries a genuinely different server value.
    routeFetch({
      system: makeSystemConfig(),
      tenant: makeTenantConfig({ oidc_client_id: "assistant-set-client-id" }),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    expect(await screen.findByLabelText(/Client ID/i)).toHaveValue("assistant-set-client-id");
  });

  it("after a successful save, a later assistant navigate still refreshes the form (Chat & Data tab)", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          if (init?.method === "PATCH") {
            return Promise.resolve(
              jsonResponse(makeSystemConfig({ tool_error_policy: "retry_all" }))
            );
          }
          return Promise.resolve(
            jsonResponse(makeSystemConfig({ tool_error_policy: "retry_read_only" }))
          );
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig()));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Chat & Data/i }));
    const policySelect = await screen.findByLabelText(/When a tool call fails/i);
    expect(policySelect).toHaveValue("retry_read_only");

    fireEvent.change(policySelect, { target: { value: "retry_all" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // A later navigate carries a genuinely different server value.
    routeFetch({
      system: makeSystemConfig({ tool_error_policy: "terminate" }),
      tenant: makeTenantConfig(),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    expect(await screen.findByLabelText(/When a tool call fails/i)).toHaveValue("terminate");
  });
});

// ── null vs "" asymmetry must not mark a no-op
// edit dirty forever ──────────────────────────────────────────────────────
//
// The server's `null` maps to `""` on load (`deriveTenantDraft`), but an
// optional tenant field's onChange writes `null` back on empty. So typing a
// character into an empty field and deleting it again leaves the visible
// value unchanged ("") but flips the draft value from `""` to `null` —
// which `shallowEqual`'s strict `===` read as dirty forever, the same
// never-converges failure mode as above.

describe("SystemPage — null/empty-string asymmetry doesn't lock a no-op edit dirty forever", () => {
  it("typing then clearing an empty optional tenant field stays pristine, so a later navigate still refreshes the form", async () => {
    routeFetch({
      system: makeSystemConfig(),
      tenant: makeTenantConfig({ frontend_url: null }),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    const frontendUrlInput = await screen.findByLabelText(/Frontend URL/i);
    expect(frontendUrlInput).toHaveValue("");

    // No-op edit: type a character, then delete it.
    fireEvent.change(frontendUrlInput, { target: { value: "x" } });
    fireEvent.change(frontendUrlInput, { target: { value: "" } });
    expect(frontendUrlInput).toHaveValue("");

    routeFetch({
      system: makeSystemConfig(),
      tenant: makeTenantConfig({ frontend_url: "https://assistant-set.example.com" }),
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    expect(await screen.findByDisplayValue("https://assistant-set.example.com")).toBeTruthy();
  });
});

// ── a partial save on one tab must not revert
// an unsaved edit on the OTHER tab ─────────────────────────────────────────
//
// `systemDraft` is shared by the Platform tab (update_channel/offline_mode/
// maintenance_mode/maintenance_message) and the Chat & Data tab
// (tool_error_policy). Each saver PATCHes only the subset it owns, but a
// save used to replace the WHOLE `systemDraft`/baseline with
// `deriveSystemDraft(updated)` — the full server row, which does not carry
// the other tab's unsaved edit — so a save on one tab reverted the other
// tab's in-progress edit instead of merely leaving it unpersisted. So
// each saver merges in only the keys it actually PATCHed.

describe("SystemPage — a partial save doesn't revert the other tab's unsaved edit", () => {
  it("keeps an unsaved Platform-tab edit (Maintenance Mode) after a Chat & Data save", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          if (init?.method === "PATCH") {
            // The server only saw `tool_error_policy` — maintenance fields
            // come back unchanged, exactly as a real exclude_unset PATCH
            // handler would report them.
            return Promise.resolve(
              jsonResponse(
                makeSystemConfig({
                  tool_error_policy: "retry_all",
                  maintenance_mode: false,
                  maintenance_message: null,
                })
              )
            );
          }
          return Promise.resolve(
            jsonResponse(
              makeSystemConfig({
                tool_error_policy: "retry_read_only",
                maintenance_mode: false,
                maintenance_message: null,
              })
            )
          );
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig()));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);

    // Unsaved edit on the Platform tab.
    const maintenanceToggle = screen.getByRole("switch", { name: /Maintenance Mode/i });
    fireEvent.click(maintenanceToggle);
    const messageField = await screen.findByLabelText(/Maintenance Message/i);
    fireEvent.change(messageField, { target: { value: "Down for maintenance" } });
    expect(messageField).toHaveValue("Down for maintenance");

    // Switch to Chat & Data and save a DIFFERENT system_config field.
    fireEvent.click(screen.getByRole("button", { name: /Chat & Data/i }));
    const policySelect = await screen.findByLabelText(/When a tool call fails/i);
    fireEvent.change(policySelect, { target: { value: "retry_all" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // Back on the Platform tab, the still-unsaved maintenance edit must
    // have survived the Chat & Data save.
    fireEvent.click(screen.getByRole("button", { name: /^Platform$/i }));
    expect(await screen.findByLabelText(/Update Channel/i)).toBeTruthy();
    expect(screen.getByRole("switch", { name: /Maintenance Mode/i })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    expect(screen.getByLabelText(/Maintenance Message/i)).toHaveValue("Down for maintenance");
  });

  it("keeps an unsaved Chat & Data edit (tool error policy) after a Platform save", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          if (init?.method === "PATCH") {
            // The server only saw `update_channel` — tool_error_policy
            // comes back unchanged.
            return Promise.resolve(
              jsonResponse(
                makeSystemConfig({
                  update_channel: "beta",
                  tool_error_policy: "retry_read_only",
                })
              )
            );
          }
          return Promise.resolve(
            jsonResponse(
              makeSystemConfig({ update_channel: "stable", tool_error_policy: "retry_read_only" })
            )
          );
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig()));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);

    // Unsaved edit on the Chat & Data tab.
    fireEvent.click(screen.getByRole("button", { name: /Chat & Data/i }));
    const policySelect = await screen.findByLabelText(/When a tool call fails/i);
    fireEvent.change(policySelect, { target: { value: "terminate" } });
    expect(policySelect).toHaveValue("terminate");

    // Switch to Platform and save a DIFFERENT system_config field.
    fireEvent.click(screen.getByRole("button", { name: /^Platform$/i }));
    const select = await screen.findByLabelText(/Update Channel/i);
    fireEvent.change(select, { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // Back on Chat & Data, the still-unsaved policy edit must have
    // survived the Platform save.
    fireEvent.click(screen.getByRole("button", { name: /Chat & Data/i }));
    expect(await screen.findByLabelText(/When a tool call fails/i)).toHaveValue("terminate");
  });
});

// ── Authentication section ─────────────────────────────────

describe("SystemPage — Authentication section", () => {
  it("shows the current auth_sources value on the Identity & SSO tab", async () => {
    routeFetch({
      system: makeSystemConfig(),
      tenant: makeTenantConfig({ auth_sources: "both" }),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));

    expect(await screen.findByText(/Both — local and SSO/i)).toBeInTheDocument();
  });

  it("opens the inline auth-sources editor with the current value pre-selected (no more dialog)", async () => {
    routeFetch({
      system: makeSystemConfig(),
      tenant: makeTenantConfig({ auth_sources: "local" }),
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    await screen.findByText(/Local only — email \+ password/i);

    fireEvent.click(screen.getByRole("button", { name: /^Change$/i }));

    const options = await screen.findByRole("radiogroup", { name: "Authentication method" });
    expect(options).toBeInTheDocument();
    const localOption = within(options).getByRole("radio", { name: "Local only" });
    expect(localOption).toHaveAttribute("aria-checked", "true");
    // No dialog anywhere — "confirmations stay modal" doesn't apply here,
    // this is a guarded-setting inline editor.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("saving a new value PATCHes /api/admin/tenant/auth-sources and updates the shown label", async () => {
    let patchedBody: unknown = null;
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          return Promise.resolve(jsonResponse(makeSystemConfig()));
        }
        if (url.includes("/api/admin/tenant/auth-sources")) {
          if (init?.method === "PATCH") {
            patchedBody = init.body ? JSON.parse(init.body as string) : null;
            return Promise.resolve(jsonResponse(makeTenantConfig({ auth_sources: "both" })));
          }
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig({ auth_sources: "local" })));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    await screen.findByText(/Local only — email \+ password/i);

    fireEvent.click(screen.getByRole("button", { name: /^Change$/i }));
    const options = await screen.findByRole("radiogroup", { name: "Authentication method" });
    fireEvent.click(within(options).getByRole("radio", { name: "Both" }));
    // Scoped to the InlineEditorBand's own "Inline editor" region — the
    // page-level StickySaveBar also renders an (unrelated) "Save" button.
    const editorBand = screen.getByRole("region", { name: "Inline editor" });
    fireEvent.click(within(editorBand).getByRole("button", { name: "Save" }));

    await vi.waitFor(() => {
      expect(patchedBody).toEqual({ auth_sources: "both" });
    });
    expect(await screen.findByText(/Both — local and SSO/i)).toBeInTheDocument();
    expect(
      screen.queryByRole("radiogroup", { name: "Authentication method" })
    ).not.toBeInTheDocument();
  });

  it("shows the server's 409 message inline and keeps the editor open on a guard-rail conflict", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/config")) {
          return Promise.resolve(jsonResponse(makeSystemConfig()));
        }
        if (url.includes("/api/admin/tenant/auth-sources")) {
          if (init?.method === "PATCH") {
            return Promise.resolve(
              jsonResponse(
                { detail: "Cannot set auth_sources to 'oidc': no OIDC issuer is configured." },
                409
              )
            );
          }
        }
        if (url.includes("/api/admin/tenant/config")) {
          return Promise.resolve(jsonResponse(makeTenantConfig({ auth_sources: "local" })));
        }
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    await screen.findByText(/Local only — email \+ password/i);

    fireEvent.click(screen.getByRole("button", { name: /^Change$/i }));
    const options = await screen.findByRole("radiogroup", { name: "Authentication method" });
    fireEvent.click(within(options).getByRole("radio", { name: "SSO only" }));
    const editorBand = screen.getByRole("region", { name: "Inline editor" });
    fireEvent.click(within(editorBand).getByRole("button", { name: "Save" }));

    expect(await screen.findByText(/no OIDC issuer is configured/i)).toBeInTheDocument();
    // The editor stays open and the label is unchanged — nothing closes or
    // navigates on a rejected change, matching the deleted dialog's own
    // behaviour.
    expect(screen.getByRole("radiogroup", { name: "Authentication method" })).toBeInTheDocument();
    expect(screen.getByText(/Local only — email \+ password/i)).toBeInTheDocument();
  });
});

// ── shared StickySaveBar + guarded inline auth-sources ────

describe("SystemPage — shared StickySaveBar", () => {
  it("Save is disabled until the active tab's draft is dirty", async () => {
    routeFetch({ system: makeSystemConfig(), tenant: makeTenantConfig() });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("Cancel discards an unsaved Platform-tab edit", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    const select = await screen.findByLabelText(/Update Channel/i);
    fireEvent.change(select, { target: { value: "beta" } });
    expect(select).toHaveValue("beta");

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByLabelText(/Update Channel/i)).toHaveValue("stable");
    expect(
      fetchStub.mock.calls.some(([, init]: [string, RequestInit?]) => init?.method === "PATCH")
    ).toBe(false);
  });

  it("switching tabs does not bleed one tab's dirty state into another's Save button", async () => {
    routeFetch({
      system: makeSystemConfig({ update_channel: "stable" }),
      tenant: makeTenantConfig(),
    });
    renderPage();
    const select = await screen.findByLabelText(/Update Channel/i);
    fireEvent.change(select, { target: { value: "beta" } });
    expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /Identity & SSO/i }));
    await screen.findByLabelText(/Client ID/i);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});

describe("SystemPage — Maximum running sandboxes", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  it("shows the stored ceiling and saves a new one with the Platform tab", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          return Promise.resolve(
            jsonResponse(makeSystemConfig({ environment_max_sandboxes_total: 35 }))
          );
        }
        return Promise.resolve(jsonResponse(makeSystemConfig()));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    const input = await screen.findByLabelText("Maximum running sandboxes (all environments)");
    expect(input).toHaveValue(20);

    fireEvent.change(input, { target: { value: "35" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ environment_max_sandboxes_total: 35 });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it.each([
    ["0"],
    ["1001"],
    ["2.5"],
    [""],
  ])("refuses %j inline and sends nothing", async (typed) => {
    routeFetch({ system: makeSystemConfig(), tenant: makeTenantConfig() });
    renderPage();
    const input = await screen.findByLabelText("Maximum running sandboxes (all environments)");
    fireEvent.change(input, { target: { value: typed } });

    expect(await screen.findByText("Enter a whole number from 1 to 1000.")).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });

  it("shows the server's refusal when the save is refused", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          return Promise.resolve(
            jsonResponse({ detail: "environment_max_sandboxes_total must be …" }, 422)
          );
        }
        return Promise.resolve(jsonResponse(makeSystemConfig()));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    const input = await screen.findByLabelText("Maximum running sandboxes (all environments)");
    fireEvent.change(input, { target: { value: "50" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText("environment_max_sandboxes_total must be …")
    ).toBeInTheDocument();
  });
});

describe("SystemPage — Running turns per user", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  async function openChatData(system = makeSystemConfig()) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          const sent = JSON.parse(init?.body as string);
          return Promise.resolve(jsonResponse({ ...system, ...sent }));
        }
        return Promise.resolve(jsonResponse(system));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Chat & Data/i }));
    return screen.findByLabelText("Running turns per user");
  }

  it("shows the stored limit and saves a new one with the Chat & Data tab", async () => {
    const input = await openChatData();
    expect(input).toHaveValue(5);

    fireEvent.change(input, { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ chat_user_running_turns_limit: 8 });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it.each([["0"], ["101"], ["2.5"], [""]])("refuses %j inline and sends nothing", async (typed) => {
    const input = await openChatData();
    fireEvent.change(input, { target: { value: typed } });

    expect(await screen.findByText("Enter a whole number from 1 to 100.")).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });

  it("shows the stored personas-per-turn cap and saves a new one", async () => {
    await openChatData();
    const cap = await screen.findByLabelText("Personas per turn");
    expect(cap).toHaveValue(3);

    fireEvent.change(cap, { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ chat_max_personas_per_turn: 1 });
  });

  it.each([
    ["0"],
    ["11"],
    ["2.5"],
    [""],
  ])("refuses a personas-per-turn cap of %j inline and sends nothing", async (typed) => {
    await openChatData();
    const cap = await screen.findByLabelText("Personas per turn");
    fireEvent.change(cap, { target: { value: typed } });

    expect(await screen.findByText("Enter a whole number from 1 to 10.")).toBeInTheDocument();
    expect(cap).toHaveAttribute("aria-invalid", "true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });
});

describe("SystemPage — Conversation history cap", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  async function openChatData(system = makeSystemConfig()) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          const sent = JSON.parse(init?.body as string);
          return Promise.resolve(jsonResponse({ ...system, ...sent }));
        }
        return Promise.resolve(jsonResponse(system));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Chat & Data/i }));
    return screen.findByLabelText("Conversation history limit");
  }

  it("shows the stored cap with its one-line explanation and saves a new one", async () => {
    const input = await openChatData();
    expect(input).toHaveValue(16000);
    expect(screen.getByText(/most conversation history/i)).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "30000" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ history_max_tokens: 30000 });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it("refuses a cap above the column's ceiling inline and sends nothing", async () => {
    const input = await openChatData();
    fireEvent.change(input, { target: { value: "2147483648" } });

    expect(
      await screen.findByText("Enter a number no larger than 2,147,483,647.")
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });

  it.each([["0"], ["-5"], ["2.5"], [""]])("refuses %j inline and sends nothing", async (typed) => {
    const input = await openChatData();
    fireEvent.change(input, { target: { value: typed } });

    expect(await screen.findByText("Enter a whole number greater than 0.")).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });
});

describe("SystemPage — Conversation summary", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  async function openChatData(system = makeSystemConfig()) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          const sent = JSON.parse(init?.body as string);
          return Promise.resolve(jsonResponse({ ...system, ...sent }));
        }
        return Promise.resolve(jsonResponse(system));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Chat & Data/i }));
    return screen.findByRole("switch", { name: "Summarise older messages" });
  }

  it("is on with a 2000 token size by default, and explains itself", async () => {
    const toggle = await openChatData();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.getByLabelText("Summary size")).toHaveValue(2000);
    expect(
      screen.getByText(/costs nothing until messages would otherwise be dropped/i)
    ).toBeInTheDocument();
  });

  it("turns the switch off and saves it", async () => {
    const toggle = await openChatData();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(screen.getByLabelText("Summary size")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ summarise_older_messages: false });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it("saves a new size", async () => {
    await openChatData();
    fireEvent.change(screen.getByLabelText("Summary size"), { target: { value: "1200" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ summary_max_tokens: 1200 });
  });

  it.each([["0"], ["-5"], ["2.5"], [""]])("refuses %j inline and sends nothing", async (typed) => {
    await openChatData();
    const input = screen.getByLabelText("Summary size");
    fireEvent.change(input, { target: { value: typed } });
    expect(await screen.findByText("Enter a whole number greater than 0.")).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBodies()).toHaveLength(0);
  });
});

describe("SystemPage - Definition sources tab", () => {
  it("has a Definition sources tab beside the others that lists the sources and hides the save bar", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/definition-sources"))
          return Promise.resolve(jsonResponse([]));
        if (url.includes("/api/admin/system/config"))
          return Promise.resolve(jsonResponse(makeSystemConfig()));
        if (url.includes("/api/admin/tenant/config"))
          return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    for (const name of ["Platform", "Identity & SSO", "Chat & Data", "Definition sources"]) {
      expect(screen.getByRole("button", { name })).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole("button", { name: "Definition sources" }));
    expect(await screen.findByTestId("definition-sources-empty")).toBeInTheDocument();
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });
});

describe("SystemPage - Sandbox runners tab", () => {
  it("has a Sandbox runners tab beside Definition sources that lists the runners and hides the save bar", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (typeof url === "string") {
        if (url.includes("/api/admin/system/sandbox-runners"))
          return Promise.resolve(
            jsonResponse({
              runners: [],
              implicit_default: {
                display_name: "Development (in-process)",
                base_url: "http://127.0.0.1:8100",
              },
            })
          );
        if (url.includes("/api/admin/system/config"))
          return Promise.resolve(jsonResponse(makeSystemConfig()));
        if (url.includes("/api/admin/tenant/config"))
          return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox runners" }));
    expect(await screen.findByTestId("implicit-sandbox-runner")).toBeInTheDocument();
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });
});

describe("SystemPage — Allow automations to write", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  async function openChatData(system = makeSystemConfig()) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          const sent = JSON.parse(init?.body as string);
          return Promise.resolve(jsonResponse({ ...system, ...sent }));
        }
        return Promise.resolve(jsonResponse(system));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Chat & Data/i }));
    return screen.findByRole("switch", { name: "Allow automations to write" });
  }

  it("is on by default and says what it does", async () => {
    const toggle = await openChatData();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByText(/approvals already given are kept but do nothing/i)
    ).toBeInTheDocument();
  });

  it("turns off and saves it", async () => {
    const toggle = await openChatData();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ automations_allow_writes: false });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it("shows a stored off value", async () => {
    const toggle = await openChatData(makeSystemConfig({ automations_allow_writes: false }));
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });
});

describe("SystemPage — the tab lives in the address", () => {
  const config = () => routeFetch({ system: makeSystemConfig(), tenant: makeTenantConfig() });

  it("opens the tab the address names", async () => {
    nav.query = "tab=chat-data";
    config();
    renderPage();
    expect(await screen.findByRole("button", { name: /Chat & Data/ })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
    expect(screen.queryByLabelText(/Update Channel/i)).toBeNull();
  });

  it("opens the first tab for an unknown or missing value", async () => {
    nav.query = "tab=nonsense";
    config();
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    expect(screen.getByRole("button", { name: /Platform/ })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
  });

  it("writes the tab to the address when it changes, replacing the entry", async () => {
    const replaceState = vi.spyOn(window.history, "replaceState");
    config();
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    fireEvent.click(screen.getByRole("button", { name: /Sandbox runners/ }));
    expect(replaceState).toHaveBeenCalledWith(null, "", "/admin/system?tab=sandbox-runners");
    expect(nav.router.push).not.toHaveBeenCalled();
    expect(nav.router.replace).not.toHaveBeenCalled();
  });

  it("opens the runner the address names on the Sandbox runners tab", async () => {
    nav.query = "tab=sandbox-runners&runner=r9";
    fetchStub.mockImplementation((url: string) => {
      if (String(url).includes("/sandbox-runners")) {
        return Promise.resolve(
          jsonResponse({
            runners: [
              {
                id: "r9",
                display_name: "Paris",
                base_url: "https://paris.test:8100",
                has_token: true,
                tls_ca: null,
                enabled: true,
                is_default: true,
                checked_at: null,
                check_ok: null,
                check_error: null,
                reported_runner_id: null,
                default_cpus: 1,
                default_memory_mib: 2048,
                default_work_mib: 1024,
                max_cpus: 1,
                max_memory_mib: 2048,
                max_work_mib: 1024,
                host_cpus: null,
                host_memory_mib: null,
                in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
                created_at: "2026-11-04T08:00:00Z",
                updated_at: "2026-11-04T08:00:00Z",
              },
            ],
            implicit_default: null,
          })
        );
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    expect(await screen.findByText("Edit Paris")).toBeInTheDocument();
  });

  it("follows the address when it later names another tab", async () => {
    config();
    const view = renderPage();
    await screen.findByLabelText(/Update Channel/i);
    nav.query = "tab=chat-data";
    view.rerender(
      <Wrapper>
        <SystemPage />
      </Wrapper>
    );
    expect(await screen.findByRole("button", { name: /Chat & Data/ })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
  });

  it("shows the first tab again when the address loses its ?tab=", async () => {
    nav.query = "tab=chat-data";
    config();
    const view = renderPage();
    await screen.findByRole("button", { name: /Chat & Data/ });
    nav.query = "";
    view.rerender(
      <Wrapper>
        <SystemPage />
      </Wrapper>
    );
    expect(await screen.findByLabelText(/Update Channel/i)).toBeInTheDocument();
  });

  it("ignores a runner in the address on another tab", async () => {
    nav.query = "tab=platform&runner=r9";
    config();
    renderPage();
    await screen.findByLabelText(/Update Channel/i);
    expect(screen.queryByText(/^Edit /)).toBeNull();
  });
});

describe("SystemPage — Phone and desktop notifications", () => {
  function patchBodies(): Record<string, unknown>[] {
    return fetchStub.mock.calls
      .filter(
        ([url, init]: [string, RequestInit?]) =>
          url.includes("/api/admin/system/config") && init?.method === "PATCH"
      )
      .map(([, init]: [string, RequestInit?]) => JSON.parse(init?.body as string));
  }

  async function openChatData(system = makeSystemConfig()) {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/admin/system/config")) {
        if (init?.method === "PATCH") {
          return Promise.resolve(jsonResponse({ ...system, ...JSON.parse(init?.body as string) }));
        }
        return Promise.resolve(jsonResponse(system));
      }
      if (url.includes("/api/admin/tenant/config")) {
        return Promise.resolve(jsonResponse(makeTenantConfig()));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Chat & Data/i }));
    return screen.findByRole("switch", { name: "Phone and desktop notifications" });
  }

  it("is on by default and says what a notification carries", async () => {
    const toggle = await openChatData();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText(/never\s+the message/i)).toBeInTheDocument();
  });

  it("turns off and saves it", async () => {
    const toggle = await openChatData();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBodies()).toHaveLength(1));
    expect(patchBodies()[0]).toMatchObject({ push_notifications_enabled: false });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it("shows a stored off value", async () => {
    const toggle = await openChatData(makeSystemConfig({ push_notifications_enabled: false }));
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });
});
