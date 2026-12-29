/**
 * Studio's sign-in in an installed app: the identity provider hands the browser back to
 * /auth/callback on Studio's own origin, which the manifest's scope ("/") keeps inside the
 * app. Only the OIDC library and the tenant-config fetch are faked.
 */
import { appManifest } from "@collhive/brand/pwa";
import { render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "./auth";
import { OidcProvider } from "./oidc";

const seen = vi.hoisted(() => ({ props: null as null | Record<string, unknown> }));

vi.mock("react-oidc-context", () => ({
  AuthProvider: ({ children, ...props }: { children: React.ReactNode }) => {
    seen.props = props;
    return <>{children}</>;
  },
  useAuth: () => ({ isAuthenticated: false, user: null }),
}));

const fetchStub = vi.hoisted(() => vi.fn());

afterEach(() => vi.unstubAllGlobals());

describe("Studio OIDC sign-in redirect", () => {
  it("returns to /auth/callback on this origin, inside the manifest scope", async () => {
    vi.stubGlobal("fetch", fetchStub);
    fetchStub.mockResolvedValue(
      new Response(
        JSON.stringify({
          oidc: { issuer: "https://idp.example.org", client_id: "studio", scopes: "openid" },
          auth_sources: "oidc",
        })
      )
    );
    render(
      <AuthProvider>
        <OidcProvider>
          <p>app</p>
        </OidcProvider>
      </AuthProvider>
    );
    await waitFor(() => expect(seen.props).not.toBeNull());
    const redirectUri = new URL(seen.props?.redirect_uri as string);
    expect(redirectUri.origin).toBe(window.location.origin);
    expect(redirectUri.pathname).toBe("/auth/callback");
    expect(redirectUri.pathname.startsWith(appManifest("studio").scope)).toBe(true);
  });
});
