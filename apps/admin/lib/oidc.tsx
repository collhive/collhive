"use client";

import { createContext, useContext, useEffect, useState } from "react";
import { AuthProvider as OidcAuthProvider, useAuth as useOidcAuth } from "react-oidc-context";
import { useAuth } from "./auth";

export { useOidcAuth };

interface OidcConfig {
  issuer: string;
  client_id: string;
  scopes: string;
}

type AuthSources = "local" | "oidc" | "both";

interface TenantFlags {
  oidcConfig: OidcConfig | null;
  devAuthEnabled: boolean;
  authSources: AuthSources;
}

async function fetchTenantFlags(): Promise<TenantFlags> {
  try {
    const res = await fetch("/api/tenant/config");
    if (!res.ok) return { oidcConfig: null, devAuthEnabled: false, authSources: "local" };
    const data = await res.json();
    const oidc = data?.oidc;
    const oidcConfig: OidcConfig | null =
      oidc?.issuer && oidc?.client_id ? (oidc as OidcConfig) : null;
    return {
      oidcConfig,
      devAuthEnabled: data?.dev_auth_enabled === true,
      authSources: (data?.auth_sources as AuthSources) ?? "local",
    };
  } catch {
    return { oidcConfig: null, devAuthEnabled: false, authSources: "local" };
  }
}

interface TenantFlagsContext {
  isOidcEnabled: boolean;
  isLocalEnabled: boolean;
  devAuthEnabled: boolean;
  /**
   * The RAW ``tenant_config.auth_sources`` value
   * — distinct from ``isOidcEnabled``, which
   * ALSO requires OIDC to actually be configured (``oidcConfig !== null``).
   * The login page's local-account fallback disclosure must render
   * whenever the tenant ACCEPTS oidc, regardless of whether it happens to
   * be configured RIGHT NOW — see that page's own usage.
   */
  authSources: AuthSources;
}

const TenantFlagsContext = createContext<TenantFlagsContext>({
  isOidcEnabled: false,
  isLocalEnabled: true,
  devAuthEnabled: false,
  authSources: "local",
});

export function useIsOidcEnabled(): boolean {
  return useContext(TenantFlagsContext).isOidcEnabled;
}

/** Whether the local email/password login form should render. */
export function useIsLocalEnabled(): boolean {
  return useContext(TenantFlagsContext).isLocalEnabled;
}

export function useDevAuthEnabled(): boolean {
  return useContext(TenantFlagsContext).devAuthEnabled;
}

/** The raw `tenant_config.auth_sources` value — see `TenantFlagsContext.authSources`. */
export function useAuthSources(): AuthSources {
  return useContext(TenantFlagsContext).authSources;
}

function TokenSync() {
  const oidcAuth = useOidcAuth();
  const { setToken } = useAuth();

  useEffect(() => {
    if (oidcAuth.isAuthenticated && oidcAuth.user?.access_token) {
      setToken(oidcAuth.user.access_token);
    }
  }, [oidcAuth.isAuthenticated, oidcAuth.user?.access_token, setToken]);

  return null;
}

export function OidcProvider({ children }: { children: React.ReactNode }) {
  // undefined = loading, null/flags = resolved
  const [flags, setFlags] = useState<TenantFlags | undefined>(undefined);

  useEffect(() => {
    fetchTenantFlags().then(setFlags);
  }, []);

  const oidcConfig = flags?.oidcConfig ?? null;
  const devAuthEnabled = flags?.devAuthEnabled ?? false;
  const authSources = flags?.authSources ?? "local";

  const contextValue: TenantFlagsContext = {
    isOidcEnabled: oidcConfig !== null && (authSources === "oidc" || authSources === "both"),
    isLocalEnabled: authSources === "local" || authSources === "both",
    devAuthEnabled,
    authSources,
  };

  if (!oidcConfig) {
    return (
      <TenantFlagsContext.Provider value={contextValue}>{children}</TenantFlagsContext.Provider>
    );
  }

  const redirectUri =
    typeof window !== "undefined" ? `${window.location.origin}/auth/callback` : "/auth/callback";

  return (
    <TenantFlagsContext.Provider value={contextValue}>
      <OidcAuthProvider
        authority={oidcConfig.issuer}
        client_id={oidcConfig.client_id}
        redirect_uri={redirectUri}
        scope={oidcConfig.scopes}
        automaticSilentRenew
        onSigninCallback={() => {
          window.history.replaceState({}, document.title, window.location.pathname);
        }}
      >
        <TokenSync />
        {children}
      </OidcAuthProvider>
    </TenantFlagsContext.Provider>
  );
}
