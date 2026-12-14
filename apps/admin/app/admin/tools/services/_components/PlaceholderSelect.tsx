"use client";

import { FIXED_PLACEHOLDERS, secretPlaceholder } from "@/lib/launchSpec";

/**
 * "Insert a placeholder": the closed set a launch spec's templates may use (the employee's
 * credential, their account token, their id and email, and the service's own secrets by
 * name). Choosing one hands its text to `onInsert` and the select returns to its prompt. It
 * offers placeholders only - a credential's value is never in this page.
 */
export function PlaceholderSelect({
  id,
  label,
  secretNames,
  onInsert,
  includeConfigFile = false,
}: {
  id: string;
  label: string;
  /** Secrets the service stores or its spec already names. */
  secretNames: readonly string[];
  onInsert: (template: string) => void;
  /** Offer `{{ config_file }}` (the path of the rendered config file). */
  includeConfigFile?: boolean;
}) {
  return (
    <select
      id={id}
      data-agent-id={id}
      aria-label={label}
      value=""
      className="text-xs"
      style={{
        background: "var(--color-surface)",
        color: "var(--color-text-secondary)",
        border: "1px solid var(--color-border-dark)",
        padding: "6px 8px",
      }}
      onChange={(e) => {
        if (e.target.value) onInsert(e.target.value);
      }}
    >
      <option value="">Insert a placeholder…</option>
      {FIXED_PLACEHOLDERS.map((p) => (
        <option key={p.template} value={p.template}>
          {p.template} — {p.label}
        </option>
      ))}
      {secretNames.map((name) => (
        <option key={name} value={secretPlaceholder(name)}>
          {secretPlaceholder(name)} — the secret {name}
        </option>
      ))}
      <option value={secretPlaceholder("NAME")}>
        {secretPlaceholder("NAME")} — a secret set on the Secrets tab
      </option>
      {includeConfigFile && (
        <option value="{{ config_file }}">{"{{ config_file }}"} — the config file's path</option>
      )}
    </select>
  );
}
