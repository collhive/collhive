"use client";

import type { McpServerResponse } from "@collhive/types";
import { Check, ClipboardCopy } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import { PasswordInput } from "@/app/admin/_components/PasswordInput";
import { OAuthFieldTag } from "./OAuthFieldTag";
import { OAuthProvenance } from "./OAuthProvenance";
import { OAuthRediscover } from "./OAuthRediscover";
import { SIGN_OUT_WARNING, sameScopes } from "./oauthForm";

export interface OAuthFieldValues {
  authorizeUrl: string;
  tokenUrl: string;
  clientId: string;
  secretValue: string;
  scopes: string;
}

/** Field-level refusals, keyed by the backend's `McpOAuthRefusal.field`. */
export type OAuthFieldErrors = Partial<
  Record<"authorize_url" | "token_url" | "client_id" | "client_secret" | "scopes", string>
>;

interface Props {
  server: McpServerResponse;
  values: OAuthFieldValues;
  onChange: (patch: Partial<OAuthFieldValues>) => void;
  editingSecret: boolean;
  onEditSecret: () => void;
  fieldErrors: OAuthFieldErrors;
  signOutWarning: boolean;
  /** The OAuth fields differ from what is stored — Re-discover waits for a save. */
  dirty: boolean;
  redirectUri: string;
  canCopyRedirect: boolean;
  copied: boolean;
  onCopyRedirect: () => void;
  onRediscovered: (updated: McpServerResponse) => void;
}

const SCOPE_DOCS: [string, string][] = [
  [
    "Jira",
    "https://developer.atlassian.com/cloud/jira/platform/scopes-for-oauth-2-3LO-and-forge-apps/",
  ],
  [
    "Salesforce",
    "https://help.salesforce.com/s/articleView?id=remoteaccess_oauth_tokens_scopes.htm",
  ],
  ["Slack", "https://api.slack.com/scopes"],
  [
    "GitHub",
    "https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps",
  ],
  ["Google", "https://developers.google.com/identity/protocols/oauth2/scopes"],
];

/**
 * The OAuth part of a native MCP server's Authentication card, on the shared admin primitives (`Field`/`Input`/`PasswordInput`/
 * `Btn`). Every field is optional: an empty authorize/token URL is
 * discovered from the server on save (RFC 9728 + RFC 8414), an empty Client
 * ID is registered automatically when the server supports it (RFC 7591),
 * and empty scopes take the server's published ones when it is discovered.
 * A stored value the admin has not edited carries its "Discovered" /
 * "Registered automatically" tag; the server's refusals render under the
 * field they concern; Re-discover refreshes the discovered values in place.
 */
export function OAuthSettingsFields({
  server,
  values,
  onChange,
  editingSecret,
  onEditSecret,
  fieldErrors,
  signOutWarning,
  dirty,
  redirectUri,
  canCopyRedirect,
  copied,
  onCopyRedirect,
  onRediscovered,
}: Props) {
  const discovered = new Set(server.oauth_discovered_fields ?? []);
  const unedited: Record<string, boolean> = {
    authorize_url: values.authorizeUrl.trim() === (server.oauth_authorize_url ?? ""),
    token_url: values.tokenUrl.trim() === (server.oauth_token_url ?? ""),
    client_id: values.clientId.trim() === (server.oauth_client_id ?? ""),
    scopes: sameScopes(values.scopes, server.oauth_scopes),
  };
  // The tag says where the STORED value came from — hidden once edited.
  const tag = (field: string, text = "Discovered") =>
    server.auth_type === "oauth" && discovered.has(field) && unedited[field] ? (
      <OAuthFieldTag text={text} />
    ) : undefined;
  const secretMasked = server.has_oauth_client_secret && !editingSecret;
  const secretHelper =
    "Optional with an automatically registered client, or a public client the server allows with PKCE.";

  return (
    <>
      {server.auth_type === "oauth" && (
        <div className="space-y-2">
          <OAuthProvenance server={server} />
          <OAuthRediscover server={server} dirty={dirty} onRediscovered={onRediscovered} />
        </div>
      )}

      <Input
        label="Authorize URL"
        id="oauth-authorize-url"
        type="url"
        value={values.authorizeUrl}
        onChange={(e) => onChange({ authorizeUrl: e.target.value })}
        placeholder="Discovered from the server when left empty"
        helper="Optional. Leave empty to discover from the server."
        error={fieldErrors.authorize_url}
        labelAccessory={tag("authorize_url")}
      />

      <Input
        label="Token URL"
        id="oauth-token-url"
        type="url"
        value={values.tokenUrl}
        onChange={(e) => onChange({ tokenUrl: e.target.value })}
        placeholder="Discovered from the server when left empty"
        helper="Optional. Leave empty to discover from the server."
        error={fieldErrors.token_url}
        labelAccessory={tag("token_url")}
      />

      <Input
        label="Client ID"
        id="oauth-client-id"
        value={values.clientId}
        onChange={(e) => onChange({ clientId: e.target.value })}
        placeholder="Registered automatically when left empty"
        autoComplete="off"
        helper="Optional. Leave Client ID empty to register CollHive automatically, if the server supports it."
        error={fieldErrors.client_id}
        labelAccessory={tag("client_id", "Registered automatically")}
      />

      {secretMasked ? (
        <Field
          label="Client Secret"
          id="oauth-client-secret"
          labelFor={null}
          helper={secretHelper}
          helperId="oauth-client-secret-help"
          error={fieldErrors.client_secret}
          errorId="oauth-client-secret-error"
        >
          {/* biome-ignore lint/a11y/useSemanticElements: a labelled group of a masked value and its Change button, not a fieldset of form controls */}
          <div
            role="group"
            aria-labelledby="oauth-client-secret-label"
            aria-describedby={
              fieldErrors.client_secret ? "oauth-client-secret-error" : "oauth-client-secret-help"
            }
            className="flex items-center gap-2"
          >
            <span className="flex-1 font-mono text-sm" style={{ color: "var(--color-text-muted)" }}>
              ••••••••••••
            </span>
            <Btn variant="secondary" size="sm" onClick={onEditSecret}>
              Change
            </Btn>
          </div>
        </Field>
      ) : (
        <PasswordInput
          label="Client Secret"
          id="oauth-client-secret"
          value={values.secretValue}
          onChange={(e) => onChange({ secretValue: e.target.value })}
          placeholder="Paste client secret"
          autoComplete="off"
          helper={secretHelper}
          error={fieldErrors.client_secret}
        />
      )}

      <div>
        <Input
          label="Scopes"
          id="oauth-scopes"
          value={values.scopes}
          onChange={(e) => onChange({ scopes: e.target.value })}
          placeholder="read:jira-work write:jira-work offline_access"
          helper="Optional. Left empty when the server is discovered, CollHive uses the scopes it publishes; clearing them later stores none. Space or comma separated."
          error={fieldErrors.scopes}
          labelAccessory={tag("scopes")}
        />
        <p className="mt-1.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
          <span style={{ color: "var(--color-text-secondary)" }}>Scope docs: </span>
          {SCOPE_DOCS.map(([name, href], index) => (
            <span key={name}>
              {index > 0 && " · "}
              <a
                href={href}
                target="_blank"
                rel="noreferrer"
                className="underline"
                style={{ color: "var(--color-accent-text)" }}
              >
                {name}
              </a>
            </span>
          ))}
        </p>
      </div>

      {signOutWarning && (
        <p
          id="oauth-sign-out-warning"
          className="rounded-none px-3 py-2 text-xs"
          style={{
            background: "color-mix(in srgb, var(--color-attention) 10%, transparent)",
            color: "var(--color-attention)",
            border: "1px solid color-mix(in srgb, var(--color-attention) 20%, transparent)",
          }}
        >
          {SIGN_OUT_WARNING}
        </p>
      )}

      <Field
        label="Redirect URI (register this in your IdP)"
        id="oauth-redirect-uri"
        labelFor={null}
      >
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
            {redirectUri}
          </code>
          {canCopyRedirect && (
            <button
              type="button"
              onClick={onCopyRedirect}
              aria-label="Copy redirect URI"
              className="shrink-0 rounded-none p-1 transition-colors"
              style={{ color: copied ? "var(--color-success)" : "var(--color-text-muted)" }}
              title="Copy to clipboard"
            >
              {copied ? <Check size={14} /> : <ClipboardCopy size={14} />}
            </button>
          )}
        </div>
      </Field>
    </>
  );
}
