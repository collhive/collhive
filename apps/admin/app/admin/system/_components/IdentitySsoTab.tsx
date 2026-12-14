"use client";

import { copyText } from "@collhive/chat-ui";
import type {
  TenantAuthSources,
  TenantConfigAdminResponse,
  TenantConfigPatch,
} from "@collhive/types";
import { Check, ClipboardCopy, KeyRound, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Field } from "@/app/admin/_components/Field";
import { AuthSourcesChange } from "./AuthSourcesChange";

const inputClass =
  "rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export function IdentitySsoTab({
  draft,
  saveError,
  onDraftChange,
  authSources,
  onAuthSourcesChanged,
}: {
  draft: TenantConfigPatch;
  saveError: string | null;
  onDraftChange: (patch: Partial<TenantConfigPatch>) => void;
  /** Current tenant_config.auth_sources — null while the page is loading. */
  authSources: TenantAuthSources | null;
  /** Called with the fresh tenant config after a successful change. */
  onAuthSourcesChanged: (updated: TenantConfigAdminResponse) => void;
}) {
  const [copied, setCopied] = useState(false);
  const [copiedPostLogout, setCopiedPostLogout] = useState(false);

  async function copyRedirectUri(uri: string) {
    const ok = await copyText(uri);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  }

  async function copyPostLogoutUri(uri: string) {
    const ok = await copyText(uri);
    if (ok) {
      setCopiedPostLogout(true);
      setTimeout(() => setCopiedPostLogout(false), 2000);
    }
  }

  return (
    <div>
      {saveError && (
        <p className="mb-4 text-xs" style={{ color: "var(--color-error)" }}>
          {saveError}
        </p>
      )}

      <div className="max-w-lg space-y-6">
        <div className="border-b pb-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <div className="mb-1 flex items-center gap-2">
            <ShieldCheck size={14} style={{ color: "var(--color-text-muted)" }} />
            <p
              className="text-xs font-semibold uppercase tracking-wider"
              style={{ color: "var(--color-text-muted)" }}
            >
              Authentication
            </p>
          </div>
          <p className="mb-4 text-xs" style={{ color: "var(--color-text-secondary)" }}>
            Which login method(s) this tenant accepts, on every login page (Studio and web chat).
          </p>
          {authSources === null ? (
            <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
              Loading…
            </p>
          ) : (
            <AuthSourcesChange current={authSources} onChanged={onAuthSourcesChanged} />
          )}
        </div>

        <div className="border-b pb-6" style={{ borderColor: "var(--color-border-dark)" }}>
          <p
            className="mb-4 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Deployment
          </p>
          <div className="space-y-4">
            <Field label="Public URL (Backend)" id="system-public-url">
              <input
                id="system-public-url"
                type="url"
                className={inputClass}
                style={inputStyle}
                value={draft.public_url ?? ""}
                onChange={(e) => onDraftChange({ public_url: e.target.value || null })}
                placeholder="https://collhive.acme.com"
              />
              <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Externally-visible URL of this CollHive deployment. Used to build OAuth callback
                URLs that your IdPs redirect to. Must match what your reverse proxy serves and what
                your OAuth app registrations expect.
              </p>
            </Field>
            <Field label="Frontend URL" id="system-frontend-url">
              <input
                id="system-frontend-url"
                type="url"
                className={inputClass}
                style={inputStyle}
                value={draft.frontend_url ?? ""}
                onChange={(e) => onDraftChange({ frontend_url: e.target.value || null })}
                placeholder="https://chat.acme.com"
              />
              <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Externally-visible URL of the employee web app frontend. Leave blank if the frontend
                is served from the same origin as the backend.
              </p>
            </Field>
          </div>
        </div>

        <div>
          <div className="mb-1 flex items-center gap-2">
            <KeyRound size={14} style={{ color: "var(--color-text-muted)" }} />
            <p
              className="text-xs font-semibold uppercase tracking-wider"
              style={{ color: "var(--color-text-muted)" }}
            >
              Identity Provider (SSO)
            </p>
          </div>
          <p className="mb-4 text-xs" style={{ color: "var(--color-text-secondary)" }}>
            Configures SSO for web chat, Studio, and the desktop app.
          </p>

          <div className="space-y-4">
            <Field label="Issuer URL" id="system-oidc-issuer">
              <input
                id="system-oidc-issuer"
                type="url"
                className={inputClass}
                style={inputStyle}
                value={draft.oidc_issuer ?? ""}
                onChange={(e) => onDraftChange({ oidc_issuer: e.target.value })}
                placeholder="https://your-idp.example.com"
              />
            </Field>

            <Field label="Client ID" id="system-oidc-client-id">
              <input
                id="system-oidc-client-id"
                className={inputClass}
                style={inputStyle}
                value={draft.oidc_client_id ?? ""}
                onChange={(e) => onDraftChange({ oidc_client_id: e.target.value })}
                placeholder="your-client-id"
                autoComplete="off"
              />
            </Field>

            <Field label="Scopes" id="system-oidc-scopes">
              <input
                id="system-oidc-scopes"
                className={inputClass}
                style={inputStyle}
                value={draft.oidc_scopes ?? ""}
                onChange={(e) => onDraftChange({ oidc_scopes: e.target.value })}
                placeholder="openid email profile"
              />
            </Field>

            <Field label="Audience" id="system-oidc-audience">
              <input
                id="system-oidc-audience"
                className={inputClass}
                style={inputStyle}
                value={draft.oidc_audience ?? ""}
                onChange={(e) => onDraftChange({ oidc_audience: e.target.value })}
                placeholder="Defaults to Client ID"
              />
              <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Optional. Set only if your IdP mints access tokens with a different audience than
                the client ID.
              </p>
            </Field>

            <div>
              <p
                className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
                style={{ color: "var(--color-text-secondary)" }}
              >
                Redirect URI
              </p>
              {draft.public_url ? (
                <div
                  className="flex items-center gap-2 rounded-none px-3.5 py-2.5"
                  style={{
                    background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                    border: "1px solid var(--color-border-dark)",
                  }}
                >
                  <code
                    className="flex-1 break-all font-mono text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {draft.public_url}/api/auth/web/callback
                  </code>
                  <button
                    type="button"
                    onClick={() => copyRedirectUri(`${draft.public_url}/api/auth/web/callback`)}
                    className="shrink-0 rounded-none p-1 transition-colors"
                    style={{
                      color: copied ? "var(--color-success)" : "var(--color-text-muted)",
                    }}
                    title="Copy to clipboard"
                  >
                    {copied ? <Check size={14} /> : <ClipboardCopy size={14} />}
                  </button>
                </div>
              ) : (
                <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  Set the Public URL (Backend) above first.
                </p>
              )}
              <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Register this URI in your IdP&apos;s OAuth application settings.
              </p>
            </div>

            <div>
              <p
                className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
                style={{ color: "var(--color-text-secondary)" }}
              >
                Post-Logout Redirect URI
              </p>
              {draft.frontend_url || draft.public_url ? (
                <div
                  className="flex items-center gap-2 rounded-none px-3.5 py-2.5"
                  style={{
                    background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                    border: "1px solid var(--color-border-dark)",
                  }}
                >
                  <code
                    className="flex-1 break-all font-mono text-xs"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {draft.frontend_url || draft.public_url}/signed-out
                  </code>
                  <button
                    type="button"
                    onClick={() =>
                      copyPostLogoutUri(`${draft.frontend_url || draft.public_url}/signed-out`)
                    }
                    className="shrink-0 rounded-none p-1 transition-colors"
                    style={{
                      color: copiedPostLogout ? "var(--color-success)" : "var(--color-text-muted)",
                    }}
                    title="Copy to clipboard"
                  >
                    {copiedPostLogout ? <Check size={14} /> : <ClipboardCopy size={14} />}
                  </button>
                </div>
              ) : (
                <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  Set the Deployment URL above first.
                </p>
              )}
              <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                Register this URI under &ldquo;Valid post logout redirect URIs&rdquo; in your IdP
                (e.g. Keycloak client settings). Required for RP-initiated logout to redirect back
                to CollHive after the IdP session is terminated.
              </p>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
