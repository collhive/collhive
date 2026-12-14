"use client";

import { useState } from "react";
import { fieldControlStyle } from "@/app/admin/_components/fieldControlStyle";

/**
 * One number of the runner's size table: a compact input in a table cell,
 * labelled for screen readers and styled as the form's other controls. CPUs are whole numbers;
 * memory and work space are GiB in steps of 0.5.
 */
export function SandboxSizeCell({
  id,
  label,
  value,
  step,
  error,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  step: "1" | "0.5";
  error?: string;
  onChange: (value: string) => void;
}) {
  const [focused, setFocused] = useState(false);
  return (
    <input
      id={id}
      data-agent-id={id}
      type="number"
      min={step === "1" ? 1 : 0.5}
      step={step}
      inputMode={step === "1" ? "numeric" : "decimal"}
      aria-label={label}
      aria-invalid={error ? true : undefined}
      aria-describedby={error ? `${id}-error` : undefined}
      value={value}
      style={{ ...fieldControlStyle({ focused, error: Boolean(error) }), width: "100%" }}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}
