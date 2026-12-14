"use client";

import type { UsageBoxesOut } from "@collhive/types";
import type { ReactNode } from "react";
import { CheckboxField } from "../tools/environments/_components/CheckboxField";

export type UsageBox = keyof UsageBoxesOut;

/** The three Show-usage boxes, in the order they appear on the line. */
export const USAGE_BOXES: { box: UsageBox; label: string }[] = [
  { box: "model", label: "Model" },
  { box: "tokens", label: "Tokens" },
  { box: "cost", label: "Cost" },
];

/**
 * "Show usage" as three independent checkboxes - Model, Tokens, Cost - for a user
 * (Advanced settings) and a group. Any combination is valid. `perBox` renders extra content under
 * one box (the Users page's "in force through ..." lines). `idFor` names each box's input.
 */
export function UsageBoxesField({
  idFor,
  value,
  onChange,
  disabled,
  helper,
  perBox,
}: {
  idFor: (box: UsageBox) => string;
  value: UsageBoxesOut;
  onChange: (next: UsageBoxesOut) => void;
  disabled?: boolean;
  helper: string;
  perBox?: (box: UsageBox) => ReactNode;
}) {
  return (
    <fieldset className="flex flex-col gap-1.5 border-0 p-0 m-0 min-w-0">
      <legend className="text-sm mb-1" style={{ color: "var(--color-text-primary)" }}>
        Show usage
      </legend>
      <div className="flex flex-wrap gap-x-5 gap-y-1.5">
        {USAGE_BOXES.map(({ box, label }) => (
          <CheckboxField
            key={box}
            id={idFor(box)}
            label={label}
            checked={value[box]}
            disabled={disabled}
            onChange={(on) => onChange({ ...value, [box]: on })}
          />
        ))}
      </div>
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        {helper}
      </p>
      {perBox && USAGE_BOXES.map(({ box }) => <div key={box}>{perBox(box)}</div>)}
    </fieldset>
  );
}
