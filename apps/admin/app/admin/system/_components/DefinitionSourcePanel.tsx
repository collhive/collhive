"use client";

import type { DefinitionSourceResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";
import { type SourceFormErrors, sourceFormErrors } from "@/lib/definitionSources";

/**
 * Add or edit a definition source: its name and base address, and the bearer
 * token. An inline panel, not a dialog (it holds typed input). The token is write-only: an
 * existing one shows as "Token set" with Replace and Clear, never its value. Changing the
 * address to another host clears the token (the server does it); the panel says so.
 */
export function DefinitionSourcePanel({
  source,
  onClose,
  onSaved,
}: {
  source: DefinitionSourceResponse | null;
  onClose: () => void;
  onSaved: (saved: DefinitionSourceResponse) => void;
}) {
  const client = useClient();
  const [name, setName] = useState(source?.display_name ?? "");
  const [url, setUrl] = useState(source?.base_url ?? "");
  const [token, setToken] = useState("");
  const [errors, setErrors] = useState<SourceFormErrors>({});
  const [saving, setSaving] = useState(false);
  const [hasToken, setHasToken] = useState(source?.has_token ?? false);

  const dirty =
    name !== (source?.display_name ?? "") || url !== (source?.base_url ?? "") || !!token;

  async function save() {
    setSaving(true);
    setErrors({});
    let saved: DefinitionSourceResponse | null = null;
    try {
      saved = source
        ? await client.admin.updateDefinitionSource(source.id, {
            display_name: name,
            base_url: url,
          })
        : await client.admin.createDefinitionSource({ display_name: name, base_url: url });
    } catch (e) {
      setErrors(sourceFormErrors(e, "The source could not be saved."));
      setSaving(false);
      return;
    }
    try {
      if (token.trim()) saved = await client.admin.setDefinitionSourceToken(saved.id, token.trim());
    } catch (e) {
      // The source exists now; only the token failed. Keep the panel on the saved source.
      onSaved(saved);
      setErrors(sourceFormErrors(e, "The token could not be saved."));
      setSaving(false);
      return;
    }
    setSaving(false);
    onSaved(saved);
    onClose();
  }

  async function clearToken() {
    if (!source) return;
    setSaving(true);
    try {
      const updated = await client.admin.clearDefinitionSourceToken(source.id);
      setHasToken(updated.has_token);
      onSaved(updated);
    } catch (e) {
      setErrors(sourceFormErrors(e, "The token could not be cleared."));
    } finally {
      setSaving(false);
    }
  }

  return (
    <InlinePanel
      title={source ? `Edit ${source.display_name}` : "Add a definition source"}
      onClose={onClose}
      dirty={dirty}
    >
      <div className="flex max-w-xl flex-col gap-4" data-testid="definition-source-panel">
        <Input
          label="Name"
          id="definition-source-name"
          value={name}
          error={errors.name}
          helper="How this source is shown in CollHive."
          onChange={(e) => setName(e.target.value)}
        />
        <Input
          label="Address"
          id="definition-source-url"
          value={url}
          error={errors.url}
          placeholder="https://host/path"
          helper="The address that serves index.json and the definition files. https only; a private address on your network is fine."
          onChange={(e) => setUrl(e.target.value)}
        />
        <div className="flex flex-col gap-2">
          {hasToken && (
            <div className="flex items-center gap-3 text-[13px]">
              <span style={{ color: "var(--color-text-primary)" }}>Token set</span>
              <Btn variant="ghost" size="sm" disabled={saving} onClick={() => void clearToken()}>
                Clear token
              </Btn>
            </div>
          )}
          <Input
            label={hasToken ? "Replace token" : "Access token (optional)"}
            id="definition-source-token"
            type="password"
            autoComplete="off"
            value={token}
            error={errors.token}
            helper="Sent as a bearer token to this address only; never shown again. Changing the address to another host removes it."
            onChange={(e) => setToken(e.target.value)}
          />
        </div>
        {errors.general && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {errors.general}
          </p>
        )}
        <div className="flex gap-2">
          <Btn
            data-agent-id="btn-save-definition-source"
            disabled={saving || !name.trim() || !url.trim()}
            onClick={() => void save()}
          >
            {saving ? "Saving..." : source ? "Save" : "Add source"}
          </Btn>
          <Btn variant="ghost" onClick={onClose}>
            Cancel
          </Btn>
        </div>
      </div>
    </InlinePanel>
  );
}
