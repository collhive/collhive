/**
 * Tests for loadBranding() — returns { ok: true, branding } on success, { ok: false }
 * on network errors or non-OK responses.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadBranding } from "./branding";

describe("loadBranding", () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("returns ok:true with displayName and welcomeMessage from the API response", async () => {
    fetchSpy.mockResolvedValue(
      new Response(
        JSON.stringify({
          app_display_name: "Acme Assistant",
          welcome_message: "Hello, how can I help?",
        }),
        { status: 200 }
      )
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.displayName).toBe("Acme Assistant");
    expect(result.branding.welcomeMessage).toBe("Hello, how can I help?");
  });

  it("returns ok:true with defaults when optional fields are absent in the response", async () => {
    fetchSpy.mockResolvedValue(new Response(JSON.stringify({}), { status: 200 }));

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.displayName).toBe("CollHive");
    expect(result.branding.welcomeMessage).toBeNull();
  });

  it("returns ok:false when the fetch call throws", async () => {
    fetchSpy.mockRejectedValue(new Error("Network error"));

    const result = await loadBranding();
    expect(result.ok).toBe(false);
  });

  it("returns ok:false when the API returns a non-OK status", async () => {
    fetchSpy.mockResolvedValue(new Response(null, { status: 503 }));

    const result = await loadBranding();
    expect(result.ok).toBe(false);
  });

  it("maps dev_auth_enabled: true from the config response to devAuthEnabled: true", async () => {
    fetchSpy.mockResolvedValue(
      new Response(
        JSON.stringify({
          app_display_name: "Acme",
          dev_auth_enabled: true,
        }),
        { status: 200 }
      )
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.devAuthEnabled).toBe(true);
  });

  it("maps dev_auth_enabled: false from the config response to devAuthEnabled: false", async () => {
    fetchSpy.mockResolvedValue(
      new Response(
        JSON.stringify({
          app_display_name: "Acme",
          dev_auth_enabled: false,
        }),
        { status: 200 }
      )
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.devAuthEnabled).toBe(false);
  });

  it("defaults devAuthEnabled to false when dev_auth_enabled is absent from the response", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ app_display_name: "Acme" }), { status: 200 })
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.devAuthEnabled).toBe(false);
  });

  it("returns ok:false when the fetch throws (devAuthEnabled not present on failure result)", async () => {
    fetchSpy.mockRejectedValue(new Error("Network error"));

    const result = await loadBranding();
    expect(result.ok).toBe(false);
  });

  // ── authSources ──────────────────────────────────────────

  it("maps auth_sources from the config response", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ app_display_name: "Acme", auth_sources: "both" }), {
        status: 200,
      })
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.authSources).toBe("both");
  });

  it("defaults authSources to 'local' when absent from the response", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ app_display_name: "Acme" }), { status: 200 })
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.authSources).toBe("local");
  });

  // ── oidcConfigured ──

  it("maps oidcConfigured to true when the response's oidc field is a config object", async () => {
    fetchSpy.mockResolvedValue(
      new Response(
        JSON.stringify({
          app_display_name: "Acme",
          auth_sources: "oidc",
          oidc: { issuer: "https://idp.example.com", client_id: "abc", scopes: "openid" },
        }),
        { status: 200 }
      )
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.oidcConfigured).toBe(true);
  });

  it("maps oidcConfigured to false when the response's oidc field is null", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ app_display_name: "Acme", auth_sources: "oidc", oidc: null }), {
        status: 200,
      })
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.oidcConfigured).toBe(false);
  });

  it("defaults oidcConfigured to false when the oidc field is absent from the response", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ app_display_name: "Acme" }), { status: 200 })
    );

    const result = await loadBranding();
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error("expected ok");
    expect(result.branding.oidcConfigured).toBe(false);
  });
});
