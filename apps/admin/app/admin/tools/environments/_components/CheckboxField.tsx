"use client";

/**
 * A labelled checkbox with an optional helper or error line — the
 * environment form's boolean flags (a parameter's "Required", a tool's
 * "Read-only" / "Destructive"), the same native checkbox the security
 * profile editor uses, with the error wired through `aria-describedby`.
 */
export function CheckboxField({
  id,
  label,
  checked,
  onChange,
  helper,
  error,
  disabled,
}: {
  id: string;
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  helper?: string;
  error?: string;
  disabled?: boolean;
}) {
  const noteId = error || helper ? `${id}-note` : undefined;
  return (
    <div className="flex flex-col gap-1">
      <label className="inline-flex items-center gap-2 text-sm" htmlFor={id}>
        <input
          id={id}
          data-agent-id={id}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          aria-invalid={error ? true : undefined}
          aria-describedby={noteId}
          onChange={(e) => onChange(e.target.checked)}
          style={{ accentColor: "var(--color-warm-authority)" }}
        />
        <span style={{ color: "var(--color-text-primary)" }}>{label}</span>
      </label>
      {(error || helper) && (
        <p
          id={noteId}
          className="text-xs"
          style={{ color: error ? "var(--color-error)" : "var(--color-text-muted)" }}
        >
          {error ?? helper}
        </p>
      )}
    </div>
  );
}
