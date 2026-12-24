"use client";

import { DETAIL_LEVELS, type DetailLevel } from "../_lib/detailLevel";
import { Select } from "./Select";

/**
 * "Answer detail level": how technical this user's (or this group's members') answers read.
 * "Not set" adds nothing to the prompt. Plain / Balanced / Technical each add one short
 * instruction to the answering prompt. `value` and `onChange` use `null` for "Not set".
 */
export function DetailLevelSelect({
  id,
  value,
  onChange,
  disabled,
  helper,
}: {
  id: string;
  value: DetailLevel;
  onChange: (next: DetailLevel) => void;
  disabled?: boolean;
  helper: string;
}) {
  return (
    <Select
      label="Answer detail level"
      id={id}
      value={value ?? ""}
      disabled={disabled}
      onChange={(e) => onChange((e.target.value || null) as DetailLevel)}
      helper={helper}
    >
      <option value="" style={{ background: "var(--color-surface-elevated)" }}>
        Not set
      </option>
      {DETAIL_LEVELS.map((l) => (
        <option
          key={l.value}
          value={l.value}
          style={{ background: "var(--color-surface-elevated)" }}
        >
          {l.label}
        </option>
      ))}
    </Select>
  );
}
