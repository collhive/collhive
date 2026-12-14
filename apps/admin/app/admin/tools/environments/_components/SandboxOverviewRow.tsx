"use client";

/** One label/value pair of the sandbox Overview. */
export function SandboxOverviewRow({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-0.5 py-1.5">
      <dt
        className="text-[11px] font-semibold uppercase"
        style={{ color: "var(--color-text-muted)" }}
      >
        {label}
      </dt>
      <dd className="text-sm" style={{ color: "var(--color-text-primary)" }}>
        {children}
      </dd>
    </div>
  );
}
