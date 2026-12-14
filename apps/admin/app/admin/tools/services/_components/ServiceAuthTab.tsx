"use client";

import type { ServiceResponse } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { PasswordInput } from "@/app/admin/_components/PasswordInput";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import { useClient } from "@/lib/client";
import {
  authChangeRemovesCredentials,
  type CredentialScheme,
  FORM_ERROR_KEY,
  type ServiceAuthDraft,
  type ServiceAuthMode,
  type ServiceErrors,
  serviceAuthDraftOf,
  serviceAuthPatchOf,
  serviceErrorText,
  serviceRefusalOf,
  validateServiceAuth,
} from "@/lib/services";
import { TabSaveRow } from "./TabSaveRow";

const SCHEME_HELP: Record<CredentialScheme, string> = {
  bearer: "The employee's credential is sent as the Bearer token.",
  basic:
    'The employee enters "username:password"; CollHive base64-encodes it. Nobody pastes base64 by hand.',
  header: "The employee's credential is sent as is, under the header name below.",
};

function sameDraft(a: ServiceAuthDraft, b: ServiceAuthDraft): boolean {
  return (
    a.mode === b.mode &&
    a.scheme === b.scheme &&
    a.header === b.header &&
    a.authorizeUrl === b.authorizeUrl &&
    a.tokenUrl === b.tokenUrl &&
    a.clientId === b.clientId &&
    a.clientSecret === b.clientSecret &&
    a.scopes === b.scopes
  );
}

/**
 * The Auth tab: how the service authenticates to the system it calls. None;
 * each employee's own credential (a bearer token, a username and password, or
 * a custom header - each employee enters theirs the first time, in the chat
 * or in Try it); or OAuth (each employee consents once). Auth is a setting,
 * not part of a version: it applies from the next call. Changing the mode or
 * the OAuth settings removes the credentials employees stored. The OAuth
 * client secret is write-only: "A secret is set" is all that is shown, and a
 * blank field keeps it.
 */
export function ServiceAuthTab({
  service,
  onSaved,
  onDirtyChange,
}: {
  service: ServiceResponse;
  onSaved: (service: ServiceResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const client = useClient();
  const [draft, setDraft] = useState(() => serviceAuthDraftOf(service));
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<ServiceErrors>({});
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);

  const dirty = !sameDraft(draft, serviceAuthDraftOf(service));
  const errors = {
    ...serverErrors,
    ...(attempted ? validateServiceAuth(draft, service) : {}),
  };
  const removes = dirty && authChangeRemovesCredentials(draft, service);
  // The credential guard: a service open to the whole web has no credential.
  const publicWeb = service.network_access === "public_web";

  const onDirtyRef = useRef(onDirtyChange);
  onDirtyRef.current = onDirtyChange;
  useEffect(() => {
    onDirtyRef.current(dirty);
  }, [dirty]);

  function update(patch: Partial<ServiceAuthDraft>) {
    setDraft((d) => ({ ...d, ...patch }));
    setServerErrors({});
    setSaved(false);
  }

  async function save() {
    setAttempted(true);
    setServerErrors({});
    if (Object.keys(validateServiceAuth(draft, service)).length > 0) return;
    setSaving(true);
    try {
      const result = await client.admin.patchService(service.id, serviceAuthPatchOf(draft));
      onSaved(result);
      setDraft(serviceAuthDraftOf(result));
      setAttempted(false);
      setSaved(true);
    } catch (e) {
      setServerErrors(
        serviceRefusalOf(e) ?? {
          [FORM_ERROR_KEY]: serviceErrorText(e, "Failed to save the authentication"),
        }
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <Card header={{ title: "Authentication" }}>
        <div className="flex flex-col gap-4">
          <Select
            id="service-auth-mode"
            label="Authentication"
            value={draft.mode}
            disabled={publicWeb}
            helper={
              publicWeb
                ? "This service can reach any public website, so it cannot have employee credentials. Change Network first."
                : undefined
            }
            error={errors.auth_type}
            onChange={(e) => update({ mode: e.target.value as ServiceAuthMode })}
          >
            <option value="none">None</option>
            <option value="static_api_key">Each employee&apos;s own credential</option>
            <option value="oauth">OAuth</option>
          </Select>

          {draft.mode === "static_api_key" && (
            <>
              <Select
                id="service-credential-scheme"
                label="Credential"
                value={draft.scheme}
                helper={SCHEME_HELP[draft.scheme]}
                error={errors.credential_scheme}
                onChange={(e) => update({ scheme: e.target.value as CredentialScheme })}
              >
                <option value="bearer">Bearer token</option>
                <option value="basic">Basic username:password</option>
                <option value="header">Custom header</option>
              </Select>
              {draft.scheme === "header" && (
                <Input
                  id="service-credential-header"
                  label="Header name"
                  value={draft.header}
                  className="font-mono"
                  spellCheck={false}
                  placeholder="X-Api-Key"
                  error={errors.credential_header}
                  onChange={(e) => update({ header: e.target.value })}
                />
              )}
            </>
          )}

          {draft.mode === "oauth" && (
            <>
              <Input
                id="service-oauth-authorize-url"
                label="Authorize URL"
                value={draft.authorizeUrl}
                className="font-mono"
                spellCheck={false}
                placeholder="https://login.example.com/oauth/authorize"
                error={errors.oauth_authorize_url}
                onChange={(e) => update({ authorizeUrl: e.target.value })}
              />
              <Input
                id="service-oauth-token-url"
                label="Token URL"
                value={draft.tokenUrl}
                className="font-mono"
                spellCheck={false}
                placeholder="https://login.example.com/oauth/token"
                error={errors.oauth_token_url}
                onChange={(e) => update({ tokenUrl: e.target.value })}
              />
              <Input
                id="service-oauth-client-id"
                label="Client ID"
                value={draft.clientId}
                className="font-mono"
                spellCheck={false}
                autoComplete="off"
                error={errors.oauth_client_id}
                onChange={(e) => update({ clientId: e.target.value })}
              />
              <PasswordInput
                id="service-oauth-client-secret"
                label="Client secret"
                value={draft.clientSecret}
                autoComplete="new-password"
                placeholder={service.has_oauth_client_secret ? "Leave blank to keep it" : ""}
                helper={
                  service.has_oauth_client_secret
                    ? "A secret is set. Type a new one to replace it; leave blank to keep it."
                    : "Write-only: it is stored encrypted and never shown again."
                }
                error={errors.oauth_client_secret}
                onChange={(e) => update({ clientSecret: e.target.value })}
              />
              <Textarea
                id="service-oauth-scopes"
                label="Scopes"
                rows={3}
                value={draft.scopes}
                spellCheck={false}
                className="font-mono"
                helper="One per line."
                onChange={(e) => update({ scopes: e.target.value })}
              />
            </>
          )}
        </div>
      </Card>

      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Changing the mode or the OAuth settings removes the credentials employees have stored for
        this service; they connect again the next time they use it. Authentication applies from the
        next call and creates no new version.
      </p>
      {removes && (
        <p
          role="status"
          data-testid="service-auth-removes-warning"
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          Saving this removes the credentials employees stored.
        </p>
      )}
      <TabSaveRow
        agentId="btn-save-service-auth"
        dirty={dirty}
        saving={saving}
        onSave={() => {
          save().catch(() => {});
        }}
        label="Save authentication"
        error={errors[FORM_ERROR_KEY]}
        note={saved ? "Saved. It applies from the next call." : null}
      />
    </div>
  );
}
