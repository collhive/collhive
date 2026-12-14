"use client";

import { X } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { type EnvRow, emptyEnvRow } from "@/lib/launchSpec";
import type { ServiceErrors } from "@/lib/services";
import { PlaceholderSelect } from "./PlaceholderSelect";

/**
 * The environment of the MCP server: one variable per row, its value a template. The server
 * is started with exactly these variables (plus PATH, HOME and TMPDIR), and the employee's
 * own credential reaches it here - by a placeholder, never as text.
 */
export function ServiceLaunchEnvRows({
  rows,
  onChange,
  errors,
  secretNames,
}: {
  rows: EnvRow[];
  onChange: (rows: EnvRow[]) => void;
  errors: ServiceErrors;
  secretNames: readonly string[];
}) {
  const patch = (key: string, change: Partial<EnvRow>) =>
    onChange(rows.map((r) => (r.key === key ? { ...r, ...change } : r)));
  return (
    <div className="flex flex-col gap-3" data-agent-id="service-launch-env">
      {errors.env && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {errors.env}
        </p>
      )}
      {rows.length === 0 && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          No environment variables. Add the ones the server reads, for example a token variable set
          to the employee's credential.
        </p>
      )}
      {rows.map((row, i) => (
        <div
          key={row.key}
          data-testid={`launch-env-row-${i}`}
          className="flex flex-col gap-2 p-3"
          style={{ border: "1px solid var(--color-border-dark)" }}
        >
          <div className="flex items-start gap-2">
            <div className="w-1/3">
              <Input
                id={`launch-env-name-${i}`}
                label="Variable"
                value={row.name}
                className="font-mono"
                placeholder="GITHUB_TOKEN"
                spellCheck={false}
                autoComplete="off"
                error={errors[`env:${row.name.trim()}`]}
                onChange={(e) => patch(row.key, { name: e.target.value })}
              />
            </div>
            <div className="flex-1">
              <Input
                id={`launch-env-value-${i}`}
                label="Value (a template)"
                value={row.value}
                className="font-mono"
                placeholder="{{ credential.value }}"
                spellCheck={false}
                autoComplete="off"
                onChange={(e) => patch(row.key, { value: e.target.value })}
              />
            </div>
            <Btn
              variant="ghost"
              size="sm"
              aria-label={`Remove ${row.name || `variable ${i + 1}`}`}
              onClick={() => onChange(rows.filter((r) => r.key !== row.key))}
            >
              <X size={14} />
            </Btn>
          </div>
          <PlaceholderSelect
            id={`launch-env-picker-${i}`}
            label={`Insert a placeholder into ${row.name || `variable ${i + 1}`}`}
            secretNames={secretNames}
            onInsert={(template) => patch(row.key, { value: row.value + template })}
          />
        </div>
      ))}
      <div>
        <Btn variant="secondary" size="sm" onClick={() => onChange([...rows, emptyEnvRow()])}>
          Add variable
        </Btn>
      </div>
    </div>
  );
}
