export function Toggle({
  id,
  checked,
  onChange,
  label,
  describedBy,
  disabled,
}: {
  id: string;
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  /** Optional id of an element describing the switch. */
  describedBy?: string;
  /** The switch cannot be changed (a rule says why, next to it). */
  disabled?: boolean;
}) {
  return (
    <div className="flex items-center justify-between">
      <label className="text-sm text-[var(--color-text-primary)]" htmlFor={id}>
        {label}
      </label>
      <button
        type="button"
        id={id}
        data-agent-id={id}
        role="switch"
        aria-checked={checked}
        aria-describedby={describedBy}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className="relative h-6 w-11 rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-50"
        style={{
          background: checked
            ? "var(--color-warm-authority)"
            : "color-mix(in srgb, var(--color-text-primary) 12%, transparent)",
        }}
      >
        <span
          className="absolute top-1 h-4 w-4 rounded-full bg-white transition-transform"
          style={{ transform: checked ? "translateX(22px)" : "translateX(4px)" }}
        />
      </button>
    </div>
  );
}
