import type { TenantConfigResponse } from "@collhive/types";

export interface Branding {
  displayName: string;
  welcomeMessage: string | null;
  devAuthEnabled: boolean;
  /** Which login method(s) this tenant accepts. */
  authSources: "local" | "oidc" | "both";
  /**
   * Whether OIDC is actually configured on this tenant
   * — the SAME `oidc !== null`
   * signal `apps/admin`'s admin login page derives its own `isOidcEnabled`
   * from (`apps/admin/lib/oidc.tsx`), surfaced here so `LoginClient` can
   * stop deriving SSO availability from `authSources` alone. `authSources`
   * says which method(s) the TENANT accepts; this says whether the SSO
   * button would actually work if rendered (issuer + client_id both set).
   */
  oidcConfigured: boolean;
}

export type BrandingResult = { ok: true; branding: Branding } | { ok: false };

export async function loadBranding(): Promise<BrandingResult> {
  // Server-side: prefer BACKEND_URL (internal network, e.g. http://backend:8000).
  // Client-side / missing: fall back to NEXT_PUBLIC_BACKEND_URL or localhost dev default.
  const backend =
    process.env.BACKEND_URL ?? process.env.NEXT_PUBLIC_BACKEND_URL ?? "http://localhost:8000";
  try {
    const resp = await fetch(`${backend}/api/tenant/config`, { cache: "no-store" });
    if (!resp.ok) return { ok: false };
    const cfg = (await resp.json()) as TenantConfigResponse;
    return {
      ok: true,
      branding: {
        displayName: cfg.app_display_name ?? "CollHive",
        welcomeMessage: cfg.welcome_message ?? null,
        devAuthEnabled: cfg.dev_auth_enabled ?? false,
        authSources: cfg.auth_sources ?? "local",
        oidcConfigured: cfg.oidc != null,
      },
    };
  } catch {
    return { ok: false };
  }
}
