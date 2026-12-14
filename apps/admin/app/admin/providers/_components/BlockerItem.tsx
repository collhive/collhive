"use client";

export function BlockerItem({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div
      className="rounded-none border p-3"
      style={{
        borderColor: "var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
      }}
    >
      <p className="mb-1 text-xs font-semibold uppercase tracking-wider text-[var(--color-text-primary)]">
        {title}
      </p>
      <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
        {children}
      </p>
    </div>
  );
}
