"use client";

import type { AdminGroupResponse } from "@collhive/types";
import { useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { InlinePanel } from "../../_components/InlinePanel";
import { Input } from "../../_components/Input";
import { apiErrorText } from "../_lib/apiErrorText";

/** The New group panel above the list: a display name only. A name already taken (409) shows under the field. */
export function NewGroupPanel({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (group: AdminGroupResponse) => void;
}) {
  const client = useClient();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    setError(null);
    try {
      onCreated(await client.admin.createGroup({ name: name.trim() }));
    } catch (err) {
      setError(apiErrorText(err, "Failed to create the group"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <InlinePanel title="New group" onClose={onClose} dirty={name.trim() !== ""}>
      <form onSubmit={submit} className="flex max-w-md flex-col gap-3">
        <Input
          label="Name"
          id="new-group-name"
          value={name}
          maxLength={200}
          onChange={(e) => {
            setName(e.target.value);
            setError(null);
          }}
          error={error ?? undefined}
          helper="Members, personas and settings are added after it is created."
        />
        <div className="flex gap-2">
          <Btn
            type="submit"
            size="sm"
            data-agent-id="btn-create-group"
            disabled={busy || !name.trim()}
          >
            Create group
          </Btn>
          <Btn variant="ghost" size="sm" onClick={onClose}>
            Cancel
          </Btn>
        </div>
      </form>
    </InlinePanel>
  );
}
