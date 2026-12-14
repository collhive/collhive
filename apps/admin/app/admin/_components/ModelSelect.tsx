"use client";

import { useEffect } from "react";
import { useAllModels } from "@/hooks/useAllModels";
import { PickerSelect } from "./PickerSelect";

interface ModelSelectProps {
  id: string;
  label: string;
  value: string;
  onChange: (id: string) => void;
  nullable?: boolean;
  /** Models not offered (e.g. the other rows of the same model list). The current `value` is always offered. */
  excludeIds?: readonly string[];
  /** Id(s) of a note about this choice, for `aria-describedby`. */
  describedBy?: string;
}

/**
 * Picks one model, labelled "<provider> / <model>"; a disabled model (or a
 * model of a disabled provider) stays pickable and says so. The list is the page-wide shared one
 * (`useAllModels` — one fetch however many pickers); the chrome is the
 * shared `PickerSelect`, the same as `ChainSelect`'s.
 */
export function ModelSelect({
  id,
  label,
  value,
  onChange,
  nullable = true,
  excludeIds,
  describedBy,
}: ModelSelectProps) {
  const { options, loading } = useAllModels();

  const filtered = options.filter((o) => o.id === value || !excludeIds?.includes(o.id));

  useEffect(() => {
    if (!nullable && !value && filtered.length > 0) {
      onChange(filtered[0].id);
    }
  }, [nullable, value, filtered, onChange]);

  return (
    <PickerSelect
      id={id}
      label={label}
      loading={loading}
      loadingText="Loading models…"
      describedBy={describedBy}
      value={value}
      onChange={onChange}
    >
      {nullable && <option value="">— none —</option>}
      {filtered.length === 0 && !nullable && (
        <option value="" disabled>
          No models configured
        </option>
      )}
      {filtered.map((o) => (
        <option
          key={o.id}
          value={o.id}
          style={{ opacity: o.enabled && o.providerEnabled ? 1 : 0.5 }}
        >
          {o.label}
          {!o.enabled ? " (disabled)" : !o.providerEnabled ? " (provider disabled)" : ""}
        </option>
      ))}
    </PickerSelect>
  );
}
