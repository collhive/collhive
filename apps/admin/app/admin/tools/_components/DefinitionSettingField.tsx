"use client";

import type { SettingView } from "@collhive/types";
import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import { CheckboxField } from "@/app/admin/tools/environments/_components/CheckboxField";
import { defaultText, isRequired, type SettingDraft, stateText } from "@/lib/definitionSettings";

/**
 * One ordinary setting as its own control: a switch, a number field with its limits, a select, a
 * text field or a list (one item per line). Beside it: the help, the default and whether the value
 * is changed from it.
 */
export function DefinitionSettingField({
  setting,
  draft,
  error,
  onChange,
}: {
  setting: SettingView;
  draft: SettingDraft;
  error?: string;
  onChange: (draft: SettingDraft) => void;
}) {
  const d = setting.declaration;
  const id = `setting-${d.name}`;
  const note = [
    d.help,
    `Default: ${defaultText(d)}.`,
    stateText(setting),
    setting.needs_setup ? "Needs setup." : undefined,
  ]
    .filter(Boolean)
    .join(" ");
  const label = isRequired(d) && d.type === "text" ? `${d.label} (required)` : d.label;

  if (d.type === "boolean") {
    return (
      <CheckboxField
        id={id}
        label={d.label}
        checked={draft === true}
        helper={note}
        onChange={(checked) => onChange(checked)}
      />
    );
  }
  if (d.type === "choice") {
    return (
      <Select
        id={id}
        label={label}
        value={String(draft)}
        error={error}
        helper={note}
        onChange={(e) => onChange(e.target.value)}
      >
        {d.choices.map((choice) => (
          <option key={choice} value={choice}>
            {choice}
          </option>
        ))}
      </Select>
    );
  }
  if (d.type === "list") {
    return (
      <Textarea
        id={id}
        label={`${label} (one item per line)`}
        rows={4}
        spellCheck={false}
        value={String(draft)}
        error={error}
        helper={note}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  if (d.type === "integer" || d.type === "number") {
    return (
      <Input
        id={id}
        label={label}
        type="number"
        inputMode={d.type === "integer" ? "numeric" : "decimal"}
        step={d.type === "integer" ? 1 : "any"}
        min={d.min ?? undefined}
        max={d.max ?? undefined}
        value={String(draft)}
        error={error}
        helper={note}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  return (
    <Input
      id={id}
      label={label}
      maxLength={d.type === "text" ? d.max_length : undefined}
      value={String(draft)}
      error={error}
      helper={note}
      autoComplete="off"
      onChange={(e) => onChange(e.target.value)}
    />
  );
}
