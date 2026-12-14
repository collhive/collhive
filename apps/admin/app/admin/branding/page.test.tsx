/**
 * Sociable tests for BrandingPage — agent navigation refresh.
 *
 * External seams mocked: fetch, next/navigation.
 * Everything else runs real (AuthProvider, useClient, createClient).
 */

import type { TenantConfigAdminResponse } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import BrandingPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// Stable router across renders — the real hook is referentially stable, and
// useClient's memo depends on `router`, so a fresh object per call would
// churn the client and re-fetch on every render.
vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return {
    useRouter: () => router,
    usePathname: () => "/admin/branding",
  };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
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

function routeFetch(config: TenantConfigAdminResponse) {
  fetchStub.mockImplementation((url: string) => {
    if (typeof url === "string" && url.includes("/api/admin/tenant/config")) {
      return Promise.resolve(jsonResponse(config));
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
      <BrandingPage />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
});

describe("BrandingPage — form population", () => {
  it("populates the Tenant Name field from the fetched config", async () => {
    routeFetch(makeTenantConfig({ tenant_name: "Acme" }));
    renderPage();
    expect(await screen.findByDisplayValue("Acme")).toBeTruthy();
  });
});

describe("BrandingPage — agent navigation refresh", () => {
  it("reloads the draft when the assistant navigates to this route", async () => {
    routeFetch(makeTenantConfig({ tenant_name: "Acme" }));
    renderPage();
    await screen.findByDisplayValue("Acme");

    routeFetch(makeTenantConfig({ tenant_name: "Freshly Renamed" }));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/branding" } })
      );
    });

    expect(await screen.findByDisplayValue("Freshly Renamed")).toBeTruthy();
  });

  it("ignores a navigation to a different route", async () => {
    routeFetch(makeTenantConfig({ tenant_name: "Acme" }));
    renderPage();
    await screen.findByDisplayValue("Acme");

    routeFetch(makeTenantConfig({ tenant_name: "Freshly Renamed" }));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/system" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByDisplayValue("Freshly Renamed")).toBeNull();
    expect(screen.getByDisplayValue("Acme")).toBeTruthy();
  });
});

// ── a dirty draft must survive a same-route reload ────────
//
// `load()` used to unconditionally re-derive the draft from the server on
// every reload — including a reload triggered by the read-only, non-confirm-
// gated `navigate` tool ("open the branding page") — silently discarding an
// admin's in-progress edits. Decision: reset the draft only when it is
// pristine (deep-equals the last-loaded server value); a dirty draft is left
// alone.

describe("BrandingPage — dirty draft survives a same-route reload", () => {
  it("keeps an admin's unsaved edit after a navigate reload, instead of reverting to the server value", async () => {
    routeFetch(makeTenantConfig({ tenant_name: "Acme" }));
    renderPage();
    const nameInput = await screen.findByDisplayValue("Acme");

    // Admin edits the field but hasn't saved yet.
    fireEvent.change(nameInput, { target: { value: "Acme (draft edit)" } });
    expect(screen.getByDisplayValue("Acme (draft edit)")).toBeTruthy();

    // Server-side value changed too (e.g. someone else's edit landed via the
    // admin agent) — the reload must NOT clobber the admin's own unsaved
    // text with either the old OR the new server value.
    routeFetch(makeTenantConfig({ tenant_name: "Server-Side Rename" }));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/branding" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByDisplayValue("Acme (draft edit)")).toBeTruthy();
    expect(screen.queryByDisplayValue("Server-Side Rename")).toBeNull();
    expect(screen.queryByDisplayValue("Acme")).toBeNull();
  });
});

// ── a successful Save must not permanently
// disable the assistant reload on this page ─────────────────────────────
//
// `save()` used to leave `lastLoadedRef` pointing at the pre-edit server
// value even after a successful PATCH. The draft then held the newly-saved
// values, which never again matched that stale baseline — so `pristine` was
// `false` forever, and every later same-route reload (including a
// legitimate assistant edit) was silently skipped. Fix: advance both the
// baseline and the draft mirror to what the PATCH actually persisted.

describe("BrandingPage — pristine baseline advances after a successful save", () => {
  it("after a successful save, a later assistant navigate still refreshes the form", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (typeof url === "string" && url.includes("/api/admin/tenant/config")) {
        if (init?.method === "PATCH") {
          return Promise.resolve(
            jsonResponse(makeTenantConfig({ tenant_name: "Edited By Admin" }))
          );
        }
        return Promise.resolve(jsonResponse(makeTenantConfig({ tenant_name: "Acme" })));
      }
      return Promise.resolve(jsonResponse({}));
    });
    renderPage();
    const nameInput = await screen.findByDisplayValue("Acme");

    fireEvent.change(nameInput, { target: { value: "Edited By Admin" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    // StickySaveBar's dirty note disappears once the save round-trips and
    // the draft becomes pristine again (no separate "Saved!" affordance —
    // converted off the header-right button onto the shared
    // StickySaveBar primitive).
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    // A later navigate carries a genuinely different server value (e.g. the
    // assistant renamed the tenant again). Before the fix this reload was
    // silently skipped because the draft never became pristine again.
    routeFetch(makeTenantConfig({ tenant_name: "Assistant Renamed" }));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/branding" } })
      );
    });

    expect(await screen.findByDisplayValue("Assistant Renamed")).toBeTruthy();
  });
});

// ── null vs "" asymmetry must not mark a no-op
// edit dirty forever ──────────────────────────────────────────────────────
//
// The server's `null` maps to `""` on load (`deriveDraft`), but an optional
// field's onChange writes `null` back on empty (`e.target.value || null`).
// So typing a character into an empty field and deleting it again leaves
// the visible value unchanged ("") but flips the draft value from `""` to
// `null` — which `draftsEqual`'s strict `===` read as dirty forever, the
// same never-converges failure mode as above.

describe("BrandingPage — null/empty-string asymmetry doesn't lock a no-op edit dirty forever", () => {
  it("typing then clearing an empty optional field stays pristine, so a later navigate still refreshes the form", async () => {
    routeFetch(makeTenantConfig({ tenant_name: "Acme", welcome_message: null }));
    renderPage();
    const welcomeInput = await screen.findByLabelText(/Welcome Message/i);
    expect(welcomeInput).toHaveValue("");

    // No-op edit: type a character, then delete it.
    fireEvent.change(welcomeInput, { target: { value: "x" } });
    fireEvent.change(welcomeInput, { target: { value: "" } });
    expect(welcomeInput).toHaveValue("");

    routeFetch(makeTenantConfig({ tenant_name: "Acme", welcome_message: "Assistant-set welcome" }));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/branding" } })
      );
    });

    expect(await screen.findByDisplayValue("Assistant-set welcome")).toBeTruthy();
  });
});
