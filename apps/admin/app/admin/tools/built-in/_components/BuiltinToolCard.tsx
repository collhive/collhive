"use client";

import type { BuiltinToolResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { Pill } from "@/app/admin/_components/Pill";
import { ToolAskControl } from "@/app/admin/_components/ToolAskControl";
import { ToolInputSchema } from "@/app/admin/_components/ToolInputSchema";
import { apiErrorText } from "@/lib/apiErrorText";
import {
  integerRangeMessage,
  integerSettingError,
  integerSettings,
  settingFromInput,
} from "@/lib/builtinTools";
import { type SchemaLookup, toolSchemaView } from "./schemaLookup";

/**
 * One built-in tool: its name and description, whether it is
 * read-only, how many personas attach it, and one number field per integer
 * setting it declares, saved together with Save (the whole settings object).
 */
export function BuiltinToolCard({
  tool,
  schemas,
  serverId,
  onSave,
}: {
  tool: BuiltinToolResponse;
  /** The built-in server's id (the tool's "Ask before running" is saved against it). */
  serverId?: string;
  /** The built-in server's synthesised manifest, for the Input schema disclosure. */
  schemas: SchemaLookup;
  /** Writes the tool's whole settings object; rejects with the server's text. */
  onSave: (tool: string, settings: Record<string, unknown>) => Promise<void>;
}) {
  const fields = integerSettings(tool.settings_schema);
  // "Ask before running" comes with the server's tool listing (the generic
  // route), merged by name; the control waits for it.
  const askTool = schemas.manifest?.find((t) => t.name === tool.name);
  const [draft, setDraft] = useState<Record<string, number | null>>(
    () => tool.settings as Record<string, number | null>
  );
  // The card is keyed on the tool name (so an open Input schema survives a
  // save); a changed stored value restarts the draft from it.
  const storedSettings = JSON.stringify(tool.settings);
  // biome-ignore lint/correctness/useExhaustiveDependencies: storedSettings stands for tool.settings
  useEffect(() => {
    setDraft(tool.settings as Record<string, number | null>);
  }, [storedSettings]);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const dirty = fields.some(
    (f) => draft[f.key] !== (tool.settings as Record<string, unknown>)[f.key]
  );
  const invalid = fields.some((f) => integerSettingError(f, draft[f.key]) !== undefined);

  async function save() {
    setSaving(true);
    setSaveError(null);
    try {
      await onSave(tool.name, { ...tool.settings, ...draft });
    } catch (e) {
      setSaveError(apiErrorText(e, "Failed to save the settings"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section
      aria-label={tool.name}
      data-agent-id={`builtin-tool-${tool.name}`}
      className="space-y-4 rounded-none border p-5"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="font-mono text-sm font-semibold text-[var(--color-text-primary)]">
          {tool.name}
        </h2>
        {tool.read_only && <Pill variant="muted">Read-only</Pill>}
        <span
          className="text-xs"
          data-testid={`builtin-tool-persona-count-${tool.name}`}
          style={{ color: "var(--color-text-secondary)" }}
        >
          {tool.persona_count === 0
            ? "Used by no personas"
            : `Used by ${tool.persona_count} persona${tool.persona_count === 1 ? "" : "s"}`}
        </span>
      </div>
      <p className="text-[13px] leading-normal" style={{ color: "var(--color-text-secondary)" }}>
        {tool.description}
      </p>
      {serverId && askTool && <ToolAskControl serverId={serverId} tool={askTool} />}
      <ToolInputSchema idKey={`builtin-${tool.name}`} {...toolSchemaView(schemas, tool.name)} />

      {fields.map((f) => (
        <Input
          key={f.key}
          label={f.label}
          id={`builtin-${tool.name}-${f.key}`}
          type="number"
          inputMode="numeric"
          min={f.min}
          max={f.max}
          step={1}
          value={draft[f.key] ?? ""}
          onChange={(e) => setDraft({ ...draft, [f.key]: settingFromInput(e.target.value) })}
          error={integerSettingError(f, draft[f.key])}
          helper={`${f.description ?? ""} ${integerRangeMessage(f)}`.trim()}
        />
      ))}

      {fields.length > 0 && (
        <div className="flex items-center gap-3">
          <Btn
            data-agent-id={`btn-save-builtin-${tool.name}`}
            disabled={!dirty || invalid || saving}
            onClick={() => void save()}
          >
            {saving ? "Saving…" : "Save"}
          </Btn>
          {saveError && (
            <p className="text-xs" role="alert" style={{ color: "var(--color-error)" }}>
              {saveError}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
