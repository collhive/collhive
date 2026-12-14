"use client";

import type { ServiceToolResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  overridesOfClass,
  serverClassLabel,
  serviceErrorText,
  TOOL_CLASS_OPTIONS,
  type ToolClass,
  toolClassOf,
} from "@/lib/services";

/**
 * One tool of a stdio MCP service: whether employees are offered it, and how it is classified
 * (which decides whether an employee is asked before it runs). Both are LIVE settings, not part
 * of a version: each change is saved at once and applies from the next call. A refusal puts the
 * old value back with the server's text.
 */
export function ServiceToolRow({
  serviceId,
  tool,
  onChanged,
}: {
  serviceId: string;
  tool: ServiceToolResponse;
  onChanged: () => void;
}) {
  const client = useClient();
  const [enabled, setEnabled] = useState(tool.enabled ?? true);
  const [toolClass, setToolClass] = useState<ToolClass>(() => toolClassOf(tool));
  const [description, setDescription] = useState(tool.description_override ?? "");
  const [savedDescription, setSavedDescription] = useState(tool.description_override ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(next: { enabled: boolean; toolClass: ToolClass; description?: string }) {
    const before = { enabled, toolClass };
    const text = (next.description ?? savedDescription).trim();
    setEnabled(next.enabled);
    setToolClass(next.toolClass);
    setSaving(true);
    setError(null);
    try {
      await client.admin.setServiceToolSetting(serviceId, tool.name, {
        enabled: next.enabled,
        ...overridesOfClass(next.toolClass),
        description: text === "" ? null : text,
      });
      setSavedDescription(text);
      setDescription(text);
      onChanged();
    } catch (e) {
      setEnabled(before.enabled);
      setToolClass(before.toolClass);
      setError(serviceErrorText(e, apiErrorText(e, "Failed to save the setting")));
    } finally {
      setSaving(false);
    }
  }

  return (
    <li
      data-testid={`service-tool-setting-${tool.name}`}
      className="flex flex-col gap-2 px-3 py-3"
      style={{ borderTop: "1px solid var(--color-border-dark)", opacity: saving ? 0.7 : 1 }}
    >
      <Toggle
        id={`service-tool-enabled-${tool.name}`}
        label={tool.name}
        checked={enabled}
        onChange={(on) => {
          if (!saving) save({ enabled: on, toolClass }).catch(() => {});
        }}
      />
      {tool.description && (
        <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {tool.description}
        </p>
      )}
      <Select
        id={`service-tool-class-${tool.name}`}
        label="Classification"
        value={toolClass}
        disabled={saving}
        helper={`The server calls it ${serverClassLabel(tool)}. A write or destructive tool asks the employee first; a read-only one does not (unless asking is set for the tool).`}
        onChange={(e) => {
          save({ enabled, toolClass: e.target.value as ToolClass }).catch(() => {});
        }}
      >
        {TOOL_CLASS_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </Select>
      <Textarea
        id={`service-tool-description-${tool.name}`}
        label="Description for the model"
        rows={3}
        value={description}
        placeholder={tool.server_description ?? tool.description ?? ""}
        helper="Replaces the server's own description. Leave it empty to use the server's."
        disabled={saving}
        onChange={(e) => setDescription(e.target.value)}
      />
      {description.trim() !== savedDescription && (
        <div>
          <Btn
            size="sm"
            variant="secondary"
            disabled={saving}
            data-agent-id={`btn-save-tool-description-${tool.name}`}
            onClick={() => {
              save({ enabled, toolClass, description }).catch(() => {});
            }}
          >
            Save description
          </Btn>
        </div>
      )}
      {!enabled && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Switched off: employees are not offered this tool and it cannot run.
        </p>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </li>
  );
}
