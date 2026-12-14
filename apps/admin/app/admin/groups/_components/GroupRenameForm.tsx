"use client";

import type { AdminGroupResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Input } from "../../_components/Input";
import { apiErrorText } from "../_lib/apiErrorText";

/** Rename one group (display name only). A name clash (409) shows under the field. */
export function GroupRenameForm({
  group,
  onSaved,
  onDirtyChange,
}: {
  group: AdminGroupResponse;
  onSaved: (group: AdminGroupResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const client = useClient();
  const [name, setName] = useState(group.name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const changed = name.trim() !== group.name && name.trim() !== "";

  useEffect(() => {
    onDirtyChange(changed);
  }, [changed, onDirtyChange]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!changed) return;
    setBusy(true);
    setError(null);
    try {
      const next = await client.admin.renameGroup(group.id, name.trim());
      setName(next.name);
      onSaved(next);
    } catch (err) {
      setError(apiErrorText(err, "Failed to rename the group"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="flex max-w-md items-start gap-2">
      <div className="flex-1">
        <Input
          label="Name"
          id={`group-name-${group.id}`}
          value={name}
          maxLength={200}
          onChange={(e) => {
            setName(e.target.value);
            setError(null);
          }}
          error={error ?? undefined}
        />
      </div>
      <div className="pt-[22px]">
        <Btn
          type="submit"
          size="sm"
          data-agent-id={`group-rename-${group.id}`}
          disabled={busy || !changed}
        >
          Rename
        </Btn>
      </div>
    </form>
  );
}
