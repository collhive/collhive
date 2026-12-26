"use client";

import type { ServiceToolResponse } from "@collhive/types";
import { useState } from "react";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { serviceErrorText } from "@/lib/services";

/**
 * One tool of a code service with its "Live view" switch. The switch is a LIVE setting, not part
 * of a version: it is saved at once and applies from the next call. It starts from what the
 * definition says (`streams_by_definition`); the admin's choice is kept by tool name across
 * versions, and switching back to what the definition says clears the choice again. A refusal
 * (a service with daemons that is not confirmed daemon-safe) puts the old value back with the
 * server's text.
 */
export function ServiceLiveViewToolRow({
  serviceId,
  tool,
  blockedByDaemons,
  onChanged,
}: {
  serviceId: string;
  tool: ServiceToolResponse;
  /** The service has daemons and the statement that none feeds the view is not saved yet. */
  blockedByDaemons: boolean;
  onChanged: () => void;
}) {
  const client = useClient();
  const [on, setOn] = useState(tool.streams ?? false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const byDefinition = tool.streams_by_definition ?? false;
  const overridden = tool.live_view_override !== null && tool.live_view_override !== undefined;

  async function save(next: boolean) {
    const before = on;
    setOn(next);
    setSaving(true);
    setError(null);
    try {
      await client.admin.setServiceToolSetting(serviceId, tool.name, {
        enabled: true,
        read_only: null,
        destructive: null,
        description: null,
        // Following the definition is stored as no choice at all.
        live_view: next === byDefinition ? null : next,
      });
      onChanged();
    } catch (e) {
      setOn(before);
      setError(serviceErrorText(e, apiErrorText(e, "Failed to save the setting")));
    } finally {
      setSaving(false);
    }
  }

  return (
    <li
      data-testid={`service-live-view-${tool.name}`}
      className="flex flex-col gap-1 px-3 py-3"
      style={{ borderTop: "1px solid var(--color-border-dark)", opacity: saving ? 0.7 : 1 }}
    >
      <Toggle
        id={`service-live-view-${tool.name}-switch`}
        label={tool.name}
        checked={on}
        disabled={saving || (blockedByDaemons && !on)}
        onChange={(next) => {
          save(next).catch(() => {});
        }}
      />
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        {overridden
          ? `Set here. The definition says ${byDefinition ? "on" : "off"}.`
          : byDefinition
            ? "On because the definition says so."
            : "Off unless you switch it on."}
      </p>
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </li>
  );
}
