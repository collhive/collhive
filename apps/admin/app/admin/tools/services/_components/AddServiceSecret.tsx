"use client";

import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";
import {
  normalizeSecretName,
  secretNameError,
  secretValueError,
  serviceErrorText,
} from "@/lib/services";

/**
 * "Add a secret": a name (upper-cased as it is typed) and its value, inline.
 * The value is write-only and emptied after saving, like every secret value
 * on the page.
 */
export function AddServiceSecret({
  serviceId,
  existing,
  onAdded,
  disabledReason,
}: {
  serviceId: string;
  existing: readonly string[];
  onAdded: () => void;
  /** Set when a secret cannot be added now (the credential guard): the controls are off. */
  disabledReason?: string;
}) {
  const client = useClient();
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [valueError, setValueError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function add() {
    const nProblem =
      secretNameError(name) ??
      (existing.includes(name) ? `${name} already exists. Use Replace value.` : undefined);
    const vProblem = secretValueError(value);
    setNameError(nProblem ?? null);
    setValueError(vProblem ?? null);
    if (nProblem || vProblem) return;
    setSaving(true);
    try {
      await client.admin.setServiceSecret(serviceId, name, value);
      setName("");
      setValue("");
      onAdded();
    } catch (e) {
      setValue("");
      setValueError(serviceErrorText(e, "Failed to save the secret"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form
      aria-label="Add a secret"
      className="flex flex-col gap-3"
      onSubmit={(e) => {
        e.preventDefault();
        add().catch(() => {});
      }}
    >
      <h3 className="text-xs font-semibold" style={{ color: "var(--color-text-secondary)" }}>
        Add a secret
      </h3>
      <div className="grid gap-3 md:grid-cols-2">
        <Input
          id="new-secret-name"
          label="Secret name"
          className="font-mono"
          value={name}
          disabled={Boolean(disabledReason)}
          placeholder="API_KEY"
          autoComplete="off"
          spellCheck={false}
          error={nameError ?? undefined}
          onChange={(e) => {
            setName(normalizeSecretName(e.target.value));
            setNameError(null);
          }}
        />
        <Input
          id="new-secret-value"
          label="Secret value"
          type="password"
          autoComplete="new-password"
          value={value}
          disabled={Boolean(disabledReason)}
          error={valueError ?? undefined}
          onChange={(e) => {
            setValue(e.target.value);
            setValueError(null);
          }}
        />
      </div>
      <div>
        <Btn
          type="submit"
          size="sm"
          data-agent-id="btn-add-secret"
          disabled={saving || Boolean(disabledReason)}
          title={disabledReason}
        >
          {saving ? "Saving…" : "Add secret"}
        </Btn>
      </div>
    </form>
  );
}
