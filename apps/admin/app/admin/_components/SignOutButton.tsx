"use client";

import { clearAppCaches } from "@collhive/brand/pwa";
import { LogOut } from "lucide-react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth";
import { useClient } from "@/lib/client";
import { useIsOidcEnabled, useOidcAuth } from "@/lib/oidc";

interface SignOutButtonProps {
  collapsed: boolean;
}

export function SignOutButton({ collapsed }: SignOutButtonProps) {
  const router = useRouter();
  const { token, clearToken } = useAuth();
  const client = useClient();
  const isOidcEnabled = useIsOidcEnabled();
  // useOidcAuth() returns undefined when called outside <OidcAuthProvider>.
  // That happens when isOidcEnabled is false (the provider is not rendered).
  const oidcAuth = useOidcAuth();

  // Use RP-initiated OIDC logout only when:
  //   1. OIDC is configured (OidcAuthProvider is mounted), AND
  //   2. We have a real OIDC session — not the dev-bypass literal "dev" token.
  const isDevToken = token === "dev";
  const useOidcLogout = isOidcEnabled && !isDevToken && oidcAuth?.isAuthenticated === true;

  async function handleSignOut() {
    // Revoke the server-side bearer session —
    // best-effort, never blocks sign-out. Skipped for the dev-bypass
    // literal token: it isn't a real session id, so the backend 401s.
    if (!isDevToken && token) {
      try {
        await client.nativeLogout();
      } catch {
        // Sign-out proceeds regardless — the client-side token is cleared
        // either way, and a stale server-side session (network blip, an
        // already-expired session) is not worth blocking on.
      }
    }

    clearToken();
    // Every cache the installed app's service worker made, before the next page loads.
    await clearAppCaches();

    if (useOidcLogout) {
      const postLogoutUri =
        typeof window !== "undefined" ? `${window.location.origin}/admin/login` : "/admin/login";
      await oidcAuth?.signoutRedirect({ post_logout_redirect_uri: postLogoutUri });
    } else {
      router.push("/admin/login");
    }
  }

  return (
    <button
      type="button"
      onClick={handleSignOut}
      data-agent-id="nav-sign-out"
      aria-label="Sign out"
      className="flex w-full items-center gap-2.5 rounded-none px-3 py-2.5 text-sm font-medium transition-colors"
      style={{
        color: "var(--color-text-secondary)",
        background: "transparent",
        borderLeft: "2px solid transparent",
      }}
    >
      <LogOut size={18} className="shrink-0" />
      {!collapsed && <span className="truncate">Sign out</span>}
    </button>
  );
}
