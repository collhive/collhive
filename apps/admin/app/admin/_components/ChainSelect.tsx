"use client";

import { useAllChains } from "@/hooks/useAllChains";
import { PickerSelect } from "./PickerSelect";

interface ChainSelectProps {
  id: string;
  label: string;
  value: string;
  onChange: (id: string) => void;
  nullable?: boolean;
  /** Chains not offered (e.g. ones already in the same model list). */
  excludeIds?: readonly string[];
  /** Id(s) of a note about this choice, for `aria-describedby`. */
  describedBy?: string;
}

/**
 * ChainSelect — picks one named model chain (defined on Admin →
 * Providers → Chains). The `ModelSelect` counterpart: the same props shape,
 * the same shared `PickerSelect` chrome and the same page-wide shared list
 * (`useAllChains` — one fetch however many pickers), so
 * `ModelListEditor` offers "a model or a chain" per entry with two
 * matching controls.
 *
 * Unlike `ModelSelect` it never auto-picks a value: a list entry is
 * always an explicit choice. A chain with no members, or with members that
 * are skipped at runtime (disabled model or provider), says so in its
 * option text.
 */
export function ChainSelect({
  id,
  label,
  value,
  onChange,
  nullable = true,
  excludeIds,
  describedBy,
}: ChainSelectProps) {
  const { options, loading } = useAllChains();
  const filtered = options.filter((o) => o.id === value || !excludeIds?.includes(o.id));

  return (
    <PickerSelect
      id={id}
      label={label}
      loading={loading}
      loadingText="Loading chains…"
      describedBy={describedBy}
      value={value}
      onChange={onChange}
    >
      {nullable && <option value="">— none —</option>}
      {!nullable && !value && (
        <option value="" disabled>
          {filtered.length === 0 ? "No chains defined" : "Choose a chain…"}
        </option>
      )}
      {filtered.map((o) => (
        <option key={o.id} value={o.id}>
          {o.label}
          {o.memberCount === 0
            ? " (empty)"
            : ` (${o.memberCount} model${o.memberCount === 1 ? "" : "s"}${
                o.unusableCount > 0 ? `, ${o.unusableCount} skipped` : ""
              })`}
        </option>
      ))}
    </PickerSelect>
  );
}
