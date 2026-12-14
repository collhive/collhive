import type { McpServerResponse } from "@collhive/types";
import { formatManifestDate } from "@/app/admin/_components/formatManifestDate";
import { AUTH_METHOD_LABELS } from "./oauthForm";

/**
 * Read-only review of an OAuth server's stored settings: where
 * they were discovered from and when, whether the consent uses PKCE (S256),
 * and how CollHive authenticates at the token endpoint. Values the admin
 * entered by hand say so.
 */
export function OAuthProvenance({ server }: { server: McpServerResponse }) {
  const method = server.oauth_token_endpoint_auth_method ?? "client_secret_post";
  const termStyle = { color: "var(--color-text-muted)" };
  const valueStyle = { color: "var(--color-text-secondary)" };
  return (
    <section
      aria-label="Discovered OAuth settings"
      className="rounded-none px-3.5 py-3 text-xs"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        border: "1px solid var(--color-border-dark)",
      }}
    >
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        <dt style={termStyle}>Source</dt>
        <dd style={valueStyle}>
          {server.oauth_discovered_at && server.oauth_issuer ? (
            <>
              Discovered from <span className="font-mono break-all">{server.oauth_issuer}</span> ·{" "}
              {formatManifestDate(server.oauth_discovered_at)}
            </>
          ) : (
            "Entered manually — nothing was discovered"
          )}
        </dd>
        <dt style={termStyle}>PKCE (S256)</dt>
        <dd style={valueStyle}>{server.oauth_pkce_s256 ? "Used" : "Not used"}</dd>
        <dt style={termStyle}>Token endpoint auth</dt>
        <dd style={valueStyle}>{AUTH_METHOD_LABELS[method] ?? method}</dd>
      </dl>
    </section>
  );
}
