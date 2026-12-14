"use client";

import type { BlueprintAdminListItem } from "@collhive/types";
import { useState } from "react";
import { InlineEditorBand } from "@/app/admin/_components/InlineEditorBand";
import { Input } from "@/app/admin/_components/Input";
import { useClient } from "@/lib/client";
import { blueprintErrorLines } from "../_lib/blueprintErrors";

/**
 * Rename a blueprint from the library: the same
 * `PATCH /api/admin/automation-blueprints/{id}` and audit row as the Admin
 * Assistant's `update_blueprint`. An inline band above the table (the admin
 * portal has no typed-input dialogs). The name is shared, so the band
 * says who it reaches: every employee who has not given the automation a name of
 * their own (their delivery and run-log conversations follow it too).
 */
export function RenameBlueprintBand({
  blueprint,
  onCancel,
  onRenamed,
}: {
  blueprint: BlueprintAdminListItem;
  onCancel: () => void;
  onRenamed: (updated: BlueprintAdminListItem) => void;
}) {
  const client = useClient();
  const [name, setName] = useState(blueprint.display_name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const trimmed = name.trim();
  const changed = trimmed !== "" && trimmed !== blueprint.display_name;

  async function save() {
    if (!changed || busy) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await client.admin.patchBlueprint(blueprint.id, { display_name: trimmed });
      onRenamed({ ...blueprint, display_name: updated.display_name });
    } catch (e) {
      setError(blueprintErrorLines(e, "Failed to rename the blueprint").join(" "));
      setBusy(false);
    }
  }

  return (
    <InlineEditorBand
      onCancel={onCancel}
      onSave={() => void save()}
      saveDisabled={!changed}
      saving={busy}
      dirty={changed}
      wide
    >
      <div className="flex flex-col gap-2" data-testid="rename-blueprint-band">
        <Input
          label="Name"
          id={`rename-blueprint-${blueprint.id}`}
          value={name}
          maxLength={255}
          onChange={(e) => {
            setName(e.target.value);
            setError(null);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              void save();
            }
          }}
          error={error ?? undefined}
        />
        <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          Renames this automation for every employee who has not given it a name of their own.
          Employees who renamed their own copy keep their name.
        </p>
      </div>
    </InlineEditorBand>
  );
}
