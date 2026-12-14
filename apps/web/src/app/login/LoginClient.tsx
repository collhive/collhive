"use client";

import { LoginScreen } from "@collhive/chat-ui";

interface Props {
  appDisplayName: string;
  devEnabled: boolean;
  error: string | null;
  /** Which login method(s) this tenant accepts. */
  authSources: "local" | "oidc" | "both";
  /**
   * Whether OIDC is actually configured on this tenant — see `Branding.oidcConfigured`'s
   * own docstring (`apps/web/src/lib/branding.ts`) for why this,
   * not `authSources` alone, must gate the SSO button: `authSources`
   * says the tenant ACCEPTS SSO, not that the IdP is actually wired up —
   * without this, a workspace on `authSources='oidc'`/`'both'` with no
   * `oidc_issuer`/`oidc_client_id` set renders a "Sign in with SSO"
   * button that can only ever bounce to `?error=oidc_not_configured`.
   */
  oidcConfigured: boolean;
}

export default function LoginClient({
  appDisplayName,
  devEnabled,
  error,
  authSources,
  oidcConfigured,
}: Props) {
  const localEnabled = authSources === "local" || authSources === "both";
  const oidcEnabled = (authSources === "oidc" || authSources === "both") && oidcConfigured;

  function handleSsoSignIn() {
    window.location.href = "/api/auth/web/login";
  }

  function handleDevSignIn() {
    window.location.href = "/api/auth/web/dev-login";
  }

  async function handleLocalSignIn(email: string, password: string): Promise<string | void> {
    try {
      const resp = await fetch("/api/auth/local/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ email, password, transport: "cookie" }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        return body?.detail ?? "Invalid email or password";
      }
      window.location.href = "/";
    } catch {
      return "Could not reach the server. Please try again.";
    }
  }

  return (
    <LoginScreen
      appDisplayName={appDisplayName}
      onSsoSignIn={oidcEnabled ? handleSsoSignIn : undefined}
      onLocalSignIn={localEnabled ? handleLocalSignIn : undefined}
      onDevSignIn={devEnabled ? handleDevSignIn : undefined}
      error={error}
    />
  );
}
