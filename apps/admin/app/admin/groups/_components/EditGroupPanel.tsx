"use client";

import type { AdminGroupResponse } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { InlinePanel } from "../../_components/InlinePanel";
import { apiErrorText } from "../_lib/apiErrorText";
import { GroupMembersSection } from "./GroupMembersSection";
import { GroupPersonasSection } from "./GroupPersonasSection";
import { GroupRenameForm } from "./GroupRenameForm";
import { GroupSettingsSection } from "./GroupSettingsSection";

/**
 * The editor under a group's row: loads the whole group, then
 * shows its name, members, personas and settings. Every change saves at once
 * and the sections share the group each call returns. No dialog.
 */
export function EditGroupPanel({
  groupId,
  groupName,
  onChanged,
  onClose,
}: {
  groupId: string;
  groupName: string;
  /** Called after any saved change, so the list's counts and badges refresh. */
  onChanged: () => void;
  onClose: () => void;
}) {
  const client = useClient();
  const [group, setGroup] = useState<AdminGroupResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getGroup(groupId)
      .then((g) => {
        if (!cancelled) setGroup(g);
      })
      .catch((e) => {
        if (!cancelled) setError(apiErrorText(e, "This group could not be loaded."));
      });
    return () => {
      cancelled = true;
    };
  }, [client, groupId]);

  function saved(next: AdminGroupResponse) {
    setGroup(next);
    onChanged();
  }

  return (
    <InlinePanel
      title={`Edit ${group?.name ?? groupName}`}
      onClose={onClose}
      contentReady={group !== null || error !== null}
      dirty={dirty}
    >
      {error ? (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      ) : group === null ? (
        <Loader2 size={14} className="animate-spin" aria-label="Loading group" />
      ) : (
        <div className="flex flex-col gap-6">
          <GroupRenameForm group={group} onSaved={saved} onDirtyChange={setDirty} />
          <GroupSettingsSection group={group} onSaved={saved} />
          <GroupPersonasSection group={group} onSaved={saved} />
          <GroupMembersSection group={group} onSaved={saved} />
        </div>
      )}
    </InlinePanel>
  );
}
