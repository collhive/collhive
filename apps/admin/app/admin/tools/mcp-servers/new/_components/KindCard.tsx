"use client";

export function KindCard({
  kind,
  label,
  description,
  selected,
  onSelect,
}: {
  kind: string;
  label: string;
  description: string;
  selected: boolean;
  onSelect: () => void;
}) {
  return (
    <button
      type="button"
      data-agent-id={`mcp-new-kind-${kind}`}
      onClick={onSelect}
      aria-pressed={selected}
      className="flex-1 rounded-none border px-4 py-3 text-left transition-colors"
      style={{
        borderColor: selected ? "var(--color-warm-authority)" : "var(--color-border-dark)",
        background: selected
          ? "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)"
          : "transparent",
      }}
    >
      <p
        className="text-sm font-semibold"
        style={{ color: selected ? "var(--color-accent-text)" : "var(--color-text-primary)" }}
      >
        {label}
      </p>
      <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
        {description}
      </p>
    </button>
  );
}
