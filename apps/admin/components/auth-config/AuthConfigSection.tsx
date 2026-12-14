"use client";

import { copyText } from "@collhive/chat-ui";
import type { McpAuthType, McpServerPatch, McpServerResponse } from "@collhive/types";
import { Check, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import { PasswordInput } from "@/app/admin/_components/PasswordInput";
import { Select } from "@/app/admin/_components/Select";
import { SwitchAuthTypeModal } from "@/app/admin/tools/mcp-servers/_components/SwitchAuthTypeModal";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { type OAuthFieldErrors, OAuthSettingsFields } from "./OAuthSettingsFields";
import { ISSUER_CHANGED_GUIDANCE, oauthRefusal, parseScopes, sameScopes } from "./oauthForm";

const AUTH_TYPES: readonly McpAuthType[] = ["none", "static_api_key", "oauth"];

function isMcpAuthType(value: string): value is McpAuthType {
  return AUTH_TYPES.some((t) => t === value);
}

/** The stored value as the select's value: NULL (and anything outside the
 *  closed set, which the DB CHECK no longer admits) shows as "none". */
function toAuthType(value: string | null): McpAuthType {
  return value !== null && isMcpAuthType(value) ? value : "none";
}

interface Props {
  server: McpServerResponse;
  onSaved: (updated: McpServerResponse) => void;
}

export function AuthConfigSection({ server, onSaved }: Props) {
  const client = useClient();

  const [authType, setAuthType] = useState<McpAuthType>(toAuthType(server.auth_type));
  const [authorizeUrl, setAuthorizeUrl] = useState(server.oauth_authorize_url ?? "");
  const [tokenUrl, setTokenUrl] = useState(server.oauth_token_url ?? "");
  const [clientId, setClientId] = useState(server.oauth_client_id ?? "");
  const [editingSecret, setEditingSecret] = useState(!server.has_oauth_client_secret);
  const [secretValue, setSecretValue] = useState("");
  const [staticKeyValue, setStaticKeyValue] = useState("");
  const [editingStaticKey, setEditingStaticKey] = useState(!server.has_static_api_key);
  // Static API key auth shape — meaningful only when
  // authType === "static_api_key". Defaults mirror the DB column defaults
  // (backend/db/migrations/versions/0102_mcp_static_credential_scope.py).
  const [credentialScope, setCredentialScope] = useState<"shared" | "per_user">(
    (server.credential_scope as "shared" | "per_user") ?? "shared"
  );
  const [credentialScheme, setCredentialScheme] = useState<"bearer" | "basic" | "header">(
    (server.credential_scheme as "bearer" | "basic" | "header") ?? "bearer"
  );
  const [credentialHeader, setCredentialHeader] = useState(
    server.credential_header ?? "Authorization"
  );
  const [scopes, setScopes] = useState((server.oauth_scopes ?? []).join(" "));
  const [showSwitchModal, setShowSwitchModal] = useState(false);
  const [pendingAuthType, setPendingAuthType] = useState<McpAuthType | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [publicUrl, setPublicUrl] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    client.admin
      .getTenantConfig()
      .then((c) => setPublicUrl(c.public_url ?? null))
      .catch(() => {});
  }, [client]);

  const [fieldErrors, setFieldErrors] = useState<OAuthFieldErrors>({});

  // Moved here from NativeEditPanel, widened: the
  // backend deletes every employee's OAuth token for this server when the
  // scopes, issuer, token URL or client change. Any URL or Client ID edit —
  // a clear included, which re-runs discovery and so can move the issuer
  // (on a hand-configured server it always sets one) — may do that; scopes
  // compare as sets, as the backend does.
  const urlsOrClientEdited =
    authorizeUrl.trim() !== (server.oauth_authorize_url ?? "") ||
    tokenUrl.trim() !== (server.oauth_token_url ?? "") ||
    clientId.trim() !== (server.oauth_client_id ?? "");
  const scopesEdited = !sameScopes(scopes, server.oauth_scopes);
  const signOutWarning = server.auth_type === "oauth" && (urlsOrClientEdited || scopesEdited);
  // Unsaved OAuth edits: Re-discover waits for a save.
  const oauthDirty = urlsOrClientEdited || scopesEdited || secretValue !== "";

  /** Show what the server stored — after a save (which may have discovered
   *  endpoints and registered a client) or a Re-discover — so
   *  the next save sends those values back rather than blanks. */
  function showStored(updated: McpServerResponse) {
    onSaved(updated);
    setAuthorizeUrl(updated.oauth_authorize_url ?? "");
    setTokenUrl(updated.oauth_token_url ?? "");
    setClientId(updated.oauth_client_id ?? "");
    setScopes((updated.oauth_scopes ?? []).join(" "));
    setEditingSecret(!updated.has_oauth_client_secret);
  }

  const redirectUri = publicUrl
    ? `${publicUrl}/api/oauth/mcp/${server.id}/callback`
    : "(set Public URL in Branding first)";

  function handleAuthTypeChange(value: string) {
    if (!isMcpAuthType(value)) return;
    const newType = value;
    if (server.auth_type === "oauth" && newType !== "oauth") {
      setPendingAuthType(newType);
      setShowSwitchModal(true);
    } else {
      setAuthType(newType);
    }
  }

  async function handleSave() {
    setSaving(true);
    setSaved(false);
    setError(null);
    setFieldErrors({});
    try {
      // For OAuth an empty field is sent as "" — empty means
      // "discover it" (URLs, scopes) or "register a client" (Client ID), and
      // clearing a stored value re-discovers it. null would keep it.
      const patch: McpServerPatch = {
        auth_type: authType,
        oauth_authorize_url: authType === "oauth" ? authorizeUrl.trim() : null,
        oauth_token_url: authType === "oauth" ? tokenUrl.trim() : null,
        oauth_client_id: authType === "oauth" ? clientId.trim() : null,
        oauth_scopes: authType === "oauth" ? parseScopes(scopes) : null,
        oauth_client_secret: authType === "oauth" && secretValue ? secretValue : undefined,
        // Sent only when typed, and only under Shared scope: the key field is
        // not rendered for Per-user, so a value typed under
        // Shared and then hidden by switching to Per-user is never sent.
        static_api_key:
          authType === "static_api_key" && credentialScope === "shared" && staticKeyValue
            ? staticKeyValue
            : undefined,
        credential_scope: authType === "static_api_key" ? credentialScope : undefined,
        credential_scheme: authType === "static_api_key" ? credentialScheme : undefined,
        credential_header:
          authType === "static_api_key" ? credentialHeader.trim() || "Authorization" : undefined,
      };
      const updated = await client.admin.patchMcpServer(server.id, patch);
      showStored(updated);
      setSaved(true);
      setSecretValue("");
      setStaticKeyValue("");
      setEditingStaticKey(!updated.has_static_api_key);
      setTimeout(() => setSaved(false), 2000);
    } catch (e: unknown) {
      // An OAuth refusal is structured ({code, field, message})
      // and renders under the field it concerns; anything else stays general.
      const refusal = oauthRefusal(e);
      if (refusal?.code === "oauth_issuer_changed") {
        // The stored secret was entered for the previous server and is never
        // carried over: open the secret field for the new one.
        setEditingSecret(true);
        setSecretValue("");
        setFieldErrors({
          [refusal.field ?? "client_id"]: `${refusal.message}. ${ISSUER_CHANGED_GUIDANCE}`,
        });
      } else if (refusal?.field) {
        setFieldErrors({ [refusal.field]: refusal.message });
      } else {
        setError(refusal?.message ?? apiErrorText(e, "Save failed"));
      }
    } finally {
      setSaving(false);
    }
  }

  async function copyRedirectUri() {
    if (!publicUrl) return;
    const ok = await copyText(redirectUri);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  }

  const keyHelper =
    credentialScope === "per_user"
      ? "The first time a tool call reaches this server, the employee is " +
        "prompted right there in the chat for their own credential — not " +
        "here. Afterwards they can replace it from their own Connected " +
        "Integrations panel. Useful when the tool identifies each person " +
        "separately. A shared key stored earlier is removed when Per-user " +
        "is saved. To refresh the server's tools, run Test Connection and " +
        "store your own credential there, then Refresh Manifest."
      : "The key below is sent on every call, for every employee.";
  const schemeHelper =
    credentialScheme === "basic"
      ? "The credential stored above (or entered by each employee, for per-user " +
        'scope) must be "username:password" — CollHive base64-encodes it; nobody ' +
        "pastes base64 by hand."
      : credentialScheme === "header"
        ? "The credential is sent verbatim under the header name below."
        : "The credential is sent verbatim as the Bearer token.";

  return (
    <div>
      <div className="mb-5 flex items-center justify-between">
        <h2 className="text-sm font-semibold text-[var(--color-text-primary)]">Authentication</h2>
        <Btn
          size="sm"
          onClick={handleSave}
          disabled={saving}
          icon={
            saving ? (
              <Loader2 size={12} className="animate-spin" />
            ) : saved ? (
              <Check size={12} />
            ) : undefined
          }
        >
          {saved ? "Saved!" : "Save Auth"}
        </Btn>
      </div>

      {error && (
        <p
          className="mb-4 rounded-none px-3 py-2 text-xs"
          style={{
            background: "color-mix(in srgb, var(--color-error) 10%, transparent)",
            color: "var(--color-error)",
          }}
        >
          {error}
        </p>
      )}

      <div className="space-y-4">
        <Select
          label="Type"
          id="auth-type-select"
          value={authType}
          onChange={(e) => handleAuthTypeChange(e.target.value)}
        >
          <option value="none">None</option>
          <option value="static_api_key">Static API Key</option>
          <option value="oauth">OAuth 2.0 (Authorization Code)</option>
        </Select>

        {authType === "static_api_key" && (
          <>
            <Select
              label="Scope"
              id="credential-scope-select"
              value={credentialScope}
              onChange={(e) => setCredentialScope(e.target.value as "shared" | "per_user")}
              helper={keyHelper}
            >
              <option value="shared">Shared — one key for everyone</option>
              <option value="per_user">Per-user — each employee enters their own</option>
            </Select>

            {credentialScope === "shared" &&
              (server.has_static_api_key && !editingStaticKey ? (
                <Field label="Static API Key" id="static-api-key-input" labelFor={null}>
                  {/* biome-ignore lint/a11y/useSemanticElements: a labelled group of a masked value and its Change button, not a fieldset of form controls */}
                  <div
                    role="group"
                    aria-labelledby="static-api-key-input-label"
                    className="flex items-center gap-2"
                  >
                    <span
                      className="flex-1 font-mono text-sm"
                      style={{ color: "var(--color-text-muted)" }}
                    >
                      ••••••••••••
                    </span>
                    <Btn variant="secondary" size="sm" onClick={() => setEditingStaticKey(true)}>
                      Change
                    </Btn>
                  </div>
                </Field>
              ) : (
                <PasswordInput
                  label="Static API Key"
                  id="static-api-key-input"
                  value={staticKeyValue}
                  onChange={(e) => setStaticKeyValue(e.target.value)}
                  placeholder="Paste API key"
                  autoComplete="off"
                />
              ))}

            <Select
              label="Header Scheme"
              id="credential-scheme-select"
              value={credentialScheme}
              onChange={(e) => setCredentialScheme(e.target.value as "bearer" | "basic" | "header")}
              helper={schemeHelper}
            >
              <option value="bearer">Bearer — Authorization: Bearer &lt;credential&gt;</option>
              <option value="basic">Basic — Authorization: Basic base64(username:password)</option>
              <option value="header">Custom header — verbatim, under the header name below</option>
            </Select>

            {credentialScheme === "header" && (
              <Input
                label="Header Name"
                id="credential-header-input"
                value={credentialHeader}
                onChange={(e) => setCredentialHeader(e.target.value)}
                placeholder="X-Api-Key"
                autoComplete="off"
              />
            )}
          </>
        )}

        {authType === "oauth" && (
          <OAuthSettingsFields
            server={server}
            values={{ authorizeUrl, tokenUrl, clientId, secretValue, scopes }}
            onChange={(patch) => {
              if (patch.authorizeUrl !== undefined) setAuthorizeUrl(patch.authorizeUrl);
              if (patch.tokenUrl !== undefined) setTokenUrl(patch.tokenUrl);
              if (patch.clientId !== undefined) setClientId(patch.clientId);
              if (patch.secretValue !== undefined) setSecretValue(patch.secretValue);
              if (patch.scopes !== undefined) setScopes(patch.scopes);
            }}
            editingSecret={editingSecret}
            onEditSecret={() => setEditingSecret(true)}
            fieldErrors={fieldErrors}
            signOutWarning={signOutWarning}
            dirty={oauthDirty}
            redirectUri={redirectUri}
            canCopyRedirect={publicUrl !== null}
            copied={copied}
            onCopyRedirect={copyRedirectUri}
            onRediscovered={showStored}
          />
        )}
      </div>

      {showSwitchModal && pendingAuthType && (
        <SwitchAuthTypeModal
          serverName={server.display_name}
          toType={pendingAuthType}
          onConfirm={() => {
            setAuthType(pendingAuthType);
            setShowSwitchModal(false);
            setPendingAuthType(null);
          }}
          onCancel={() => {
            setShowSwitchModal(false);
            setPendingAuthType(null);
          }}
        />
      )}
    </div>
  );
}
