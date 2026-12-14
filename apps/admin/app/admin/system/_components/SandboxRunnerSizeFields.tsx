"use client";

import {
  hostText,
  hostWarning,
  type RunnerSizeDraft,
  type SizeField,
  sizeValueOf,
} from "@/lib/sandboxSizes";
import { SandboxSizeCell } from "./SandboxSizeCell";

const ROWS: {
  key: "cpus" | "memory_mib" | "work_mib";
  label: string;
  aria: string;
  unit: string;
  step: "1" | "0.5";
}[] = [
  { key: "cpus", label: "CPUs", aria: "CPUs", unit: "", step: "1" },
  { key: "memory_mib", label: "Memory", aria: "memory", unit: "GiB", step: "0.5" },
  { key: "work_mib", label: "Work space (/work)", aria: "work space", unit: "GiB", step: "0.5" },
];

/**
 * The "Sandbox size" group of the runner panel: a small table with a row
 * for CPUs, memory and the `/work` space and a column for the Default (what a record that asks
 * for nothing gets) and the Maximum (the most it may ask for). Memory and work space are typed in
 * GiB, stored as MiB. Under it, the host's capacity once the runner's check reported it, and a
 * warning when a maximum is more than the host has. Server refusals show under the cell they
 * name.
 */
export function SandboxRunnerSizeFields({
  draft,
  errors,
  host,
  isNew,
  onChange,
}: {
  /** A runner not saved yet: the server may raise its memory maximum on create. */
  isNew?: boolean;
  draft: RunnerSizeDraft;
  errors: Partial<Record<SizeField, string>>;
  host: { host_cpus?: number | null; host_memory_mib?: number | null };
  onChange: (field: SizeField, value: string) => void;
}) {
  const hostLine = hostText(host);
  const warning = hostWarning(host, {
    cpus: sizeValueOf("max_cpus", draft.max_cpus),
    memoryMib: sizeValueOf("max_memory_mib", draft.max_memory_mib),
  });
  const refused = Object.entries(errors) as [SizeField, string][];
  return (
    <fieldset
      className="m-0 flex min-w-0 flex-col gap-2 p-0"
      data-testid="sandbox-runner-size"
      style={{ border: "none" }}
    >
      <legend
        className="p-0 text-[11px] font-semibold"
        style={{ color: "var(--color-text-secondary)" }}
      >
        Sandbox size
      </legend>
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        What an environment or service on this runner gets when it asks for nothing, and the most it
        may ask for. Work space is memory-backed and counts against the memory.
      </p>
      <table className="w-full max-w-md border-collapse text-[13px]">
        <thead>
          <tr style={{ color: "var(--color-text-muted)" }}>
            <th className="py-1 pr-3 text-left text-[11px] font-semibold" scope="col">
              <span className="sr-only">Size</span>
            </th>
            <th className="px-1 py-1 text-left text-[11px] font-semibold" scope="col">
              Default
            </th>
            <th className="px-1 py-1 text-left text-[11px] font-semibold" scope="col">
              Maximum
            </th>
          </tr>
        </thead>
        <tbody>
          {ROWS.map((row) => {
            const def = `default_${row.key}` as SizeField;
            const max = `max_${row.key}` as SizeField;
            return (
              <tr key={row.key}>
                <th
                  scope="row"
                  className="py-1 pr-3 text-left font-normal"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {row.label}
                  {row.unit && (
                    <span className="ml-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
                      ({row.unit})
                    </span>
                  )}
                </th>
                <td className="px-1 py-1">
                  <SandboxSizeCell
                    id={`sandbox-runner-${def}`}
                    label={`Default ${row.aria}`}
                    value={draft[def]}
                    step={row.step}
                    error={errors[def]}
                    onChange={(v) => onChange(def, v)}
                  />
                </td>
                <td className="px-1 py-1">
                  <SandboxSizeCell
                    id={`sandbox-runner-${max}`}
                    label={`Maximum ${row.aria}`}
                    value={draft[max]}
                    step={row.step}
                    error={errors[max]}
                    onChange={(v) => onChange(max, v)}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {isNew && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          On create the memory maximum is raised to the largest memory a service already asks for;
          the saved value is shown after Save.
        </p>
      )}
      {refused.map(([field, message]) => (
        <p
          key={field}
          id={`sandbox-runner-${field}-error`}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {message}
        </p>
      ))}
      {hostLine && (
        <p
          className="text-xs"
          data-testid="sandbox-runner-host"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {hostLine}
        </p>
      )}
      {warning && (
        <p
          role="status"
          className="text-xs"
          data-testid="sandbox-runner-host-warning"
          style={{ color: "var(--color-warning)" }}
        >
          {warning}
        </p>
      )}
    </fieldset>
  );
}
