"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { useAuth } from "@/lib/auth";
import { useAuthSources, useDevAuthEnabled, useIsLocalEnabled, useIsOidcEnabled } from "@/lib/oidc";
import { BrandMark } from "../_components/BrandMark";
import { LocalLoginForm } from "./_components/LocalLoginForm";
import { OidcLoginButton } from "./_components/OidcLoginButton";

export default function AdminLoginPage() {
  const router = useRouter();
  const { setToken } = useAuth();
  const isOidcEnabled = useIsOidcEnabled();
  const isLocalEnabled = useIsLocalEnabled();
  const authSources = useAuthSources();
  const devAuthEnabled = useDevAuthEnabled();
  // Under auth_sources='oidc' the
  // local form is hidden by default (isLocalEnabled is false), but the
  // bootstrap admin can ALWAYS sign in locally as the OIDC-lockout
  // recovery path. This reveals the SAME LocalLoginForm behind a small
  // disclosure so that recovery is actually reachable from a browser, not
  // just a hand-written HTTP call. Server-side, POST /api/auth/local/login
  // already restricts who can succeed here to the bootstrap admin in this
  // state — everyone else gets the same generic 401 as always.
  //
  // Gated on `authSources === "oidc"`
  // — NOT `isOidcEnabled`, which also requires OIDC to
  // be currently configured (`oidcConfig !== null`). Before this fix, an
  // `auth_sources='oidc'` workspace whose OIDC config had been cleared
  // rendered NEITHER the local
  // form NOR this disclosure — no sign-in affordance at all, other than a
  // (disabled-in-production) dev button. The disclosure must be reachable
  // precisely because it's the recovery path for exactly this state.
  const showLocalFallbackDisclosure = !isLocalEnabled && authSources === "oidc";
  const [showLocalFallback, setShowLocalFallback] = useState(false);

  function signInDev() {
    setToken("dev");
    router.push("/admin");
  }

  return (
    <div
      className="flex flex-1 items-center justify-center"
      style={{ background: "var(--color-ink)" }}
    >
      <div
        className="w-full max-w-sm rounded-none border p-8 shadow-2xl"
        style={{ background: "var(--color-surface)", borderColor: "var(--color-border-dark)" }}
      >
        <div className="mb-6 flex items-center gap-3">
          <BrandMark className="h-6 w-6" />
          <span
            className="text-sm font-bold text-[var(--color-text-primary)]"
            style={{ letterSpacing: "0.12em" }}
          >
            COLLHIVE STUDIO
          </span>
        </div>

        <div className="space-y-3">
          {isLocalEnabled && <LocalLoginForm />}

          {isLocalEnabled && isOidcEnabled && (
            <div className="flex items-center gap-3">
              <div
                className="flex-1 border-t"
                style={{ borderColor: "var(--color-border-dark)" }}
              />
              <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                or
              </span>
              <div
                className="flex-1 border-t"
                style={{ borderColor: "var(--color-border-dark)" }}
              />
            </div>
          )}

          {isOidcEnabled && <OidcLoginButton />}

          {showLocalFallbackDisclosure &&
            (showLocalFallback ? (
              <>
                {/* Only divide from the SSO button when one is actually
                    rendered above (isOidcEnabled) — under authSources='oidc'
                    with OIDC not yet configured, this disclosure is the
                    ONLY sign-in affordance on the page, so there is
                    nothing to separate it from. */}
                {isOidcEnabled && (
                  <div className="flex items-center gap-3">
                    <div
                      className="flex-1 border-t"
                      style={{ borderColor: "var(--color-border-dark)" }}
                    />
                    <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                      or
                    </span>
                    <div
                      className="flex-1 border-t"
                      style={{ borderColor: "var(--color-border-dark)" }}
                    />
                  </div>
                )}
                <LocalLoginForm />
              </>
            ) : (
              <button
                type="button"
                data-agent-id="local-login-fallback-link"
                onClick={() => setShowLocalFallback(true)}
                className="w-full text-center text-xs underline transition-opacity hover:opacity-80"
                style={{ color: "var(--color-text-muted)" }}
              >
                Sign in with a local account
              </button>
            ))}

          {devAuthEnabled && (
            <>
              {(isOidcEnabled || isLocalEnabled) && (
                <div className="flex items-center gap-3">
                  <div
                    className="flex-1 border-t"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  />
                  <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                    or
                  </span>
                  <div
                    className="flex-1 border-t"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  />
                </div>
              )}
              <div
                className="rounded-none px-4 py-3 text-xs font-medium"
                // --pill-wash-attention (globals.css), not a literal
                // color-mix() (caught
                // by the widened contrast walk's light-theme pass at
                // 4.33:1, same fill-vs-text-own-wash bug handled elsewhere).
                style={{
                  background: "var(--pill-wash-attention)",
                  color: "var(--color-attention)",
                }}
              >
                Dev bypass mode — no OIDC required. Do not use in production.
              </div>
              <button
                type="button"
                onClick={signInDev}
                className="w-full rounded-none px-4 py-2.5 text-sm font-semibold transition-opacity hover:opacity-90"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
                  color: "var(--color-text-secondary)",
                  border: "1px solid var(--color-border-dark)",
                }}
              >
                Sign in as dev admin
              </button>
            </>
          )}

          {!isOidcEnabled && !isLocalEnabled && !devAuthEnabled && (
            <p className="text-center text-sm" style={{ color: "var(--color-text-muted)" }}>
              Authentication is not configured for this workspace.
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
