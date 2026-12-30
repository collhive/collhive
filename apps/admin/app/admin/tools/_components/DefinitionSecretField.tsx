"use client";

import type { SettingView } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";
import { isRequired, stateText } from "@/lib/definitionSettings";
import { serviceErrorText } from "@/lib/services";

/**
 * A secret setting: write-only. It shows whether a value is set (never the value) and offers Set,
 * Replace and Clear. The typed value is emptied whether the save worked or not.
 */
export function DefinitionSecretField({
  kind,
  recordId,
  setting,
  onChanged,
}: {
  kind: "environments" | "services";
  recordId: string;
  setting: SettingView;
  onChanged: () => void;
}) {
  const client = useClient();
  const { name, label, help } = setting.declaration;
  const required = isRequired(setting.declaration);
  const isSet = Boolean(setting.is_set);
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function save() {
    if (value === "") {
      setError("Enter a value.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await client.admin.setDefinitionSecret(kind, recordId, name, value);
      setEditing(false);
      onChanged();
    } catch (e) {
      setError(serviceErrorText(e, "Failed to save the secret"));
    } finally {
      setValue("");
      setBusy(false);
    }
  }

  async function clear() {
    setBusy(true);
    setError(null);
    try {
      await client.admin.clearDefinitionSecret(kind, recordId, name);
      onChanged();
    } catch (e) {
      setError(serviceErrorText(e, "Failed to clear the secret"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-1" data-agent-id={`setting-${name}`}>
      <div className="flex items-center gap-2 text-sm">
        <span style={{ color: "var(--color-text-primary)" }}>{label}</span>
        {required ? (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            required
          </span>
        ) : null}
        <span
          className="text-xs"
          style={{ color: isSet ? "var(--color-text-muted)" : "var(--color-attention)" }}
        >
          {stateText(setting)}
        </span>
      </div>
      {help ? (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {help}
        </p>
      ) : null}
      {editing ? (
        <form
          aria-label={`${isSet ? "Replace" : "Set"} ${label}`}
          className="flex flex-col gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            save().catch(() => {});
          }}
        >
          <Input
            id={`setting-secret-${name}`}
            label={`New value for ${label}`}
            type="password"
            autoComplete="new-password"
            autoCapitalize="off"
            spellCheck={false}
            value={value}
            error={error ?? undefined}
            onChange={(e) => {
              setValue(e.target.value);
              setError(null);
            }}
          />
          <div className="flex items-center gap-2">
            <Btn type="submit" size="sm" disabled={busy}>
              {busy ? "Saving…" : "Save value"}
            </Btn>
            <Btn
              variant="ghost"
              size="sm"
              disabled={busy}
              onClick={() => {
                setEditing(false);
                setValue("");
                setError(null);
              }}
            >
              Cancel
            </Btn>
          </div>
        </form>
      ) : (
        <div className="flex items-center gap-2">
          <Btn size="sm" variant="ghost" disabled={busy} onClick={() => setEditing(true)}>
            {isSet ? "Replace value" : "Set value"}
          </Btn>
          {isSet ? (
            <Btn size="sm" variant="ghost" disabled={busy} onClick={() => clear().catch(() => {})}>
              Clear
            </Btn>
          ) : null}
          {error ? (
            <span role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
              {error}
            </span>
          ) : null}
        </div>
      )}
    </div>
  );
}
