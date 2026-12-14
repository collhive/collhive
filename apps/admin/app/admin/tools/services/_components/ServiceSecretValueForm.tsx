"use client";

import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";
import { secretValueError, serviceErrorText } from "@/lib/services";

/**
 * The inline form that sets or replaces one secret's value (never a dialog).
 * The input is a password field the browser does not fill or remember. The
 * value is write-only: it goes to the server once, and the field is emptied
 * whether the save worked or not - nothing on the page ever shows it again.
 */
export function ServiceSecretValueForm({
  serviceId,
  name,
  replacing,
  onDone,
  onCancel,
}: {
  serviceId: string;
  name: string;
  replacing: boolean;
  onDone: () => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function save() {
    const problem = secretValueError(value);
    if (problem) {
      setError(problem);
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await client.admin.setServiceSecret(serviceId, name, value);
      setValue("");
      onDone();
    } catch (e) {
      setValue("");
      setError(serviceErrorText(e, "Failed to save the secret"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form
      aria-label={`${replacing ? "Replace" : "Set"} the value of ${name}`}
      className="flex flex-col gap-2 px-4 py-3"
      onSubmit={(e) => {
        e.preventDefault();
        save().catch(() => {});
      }}
    >
      <Input
        id={`secret-value-${name}`}
        label={`New value for ${name}`}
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
        <Btn type="submit" size="sm" data-agent-id={`btn-save-secret-${name}`} disabled={saving}>
          {saving ? "Saving…" : "Save value"}
        </Btn>
        <Btn variant="ghost" size="sm" disabled={saving} onClick={onCancel}>
          Cancel
        </Btn>
      </div>
    </form>
  );
}
