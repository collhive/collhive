"use client";

const muted = { color: "var(--color-text-muted)" } as const;

/** One labelled value on a process card. */
export function ProcessField({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-[11px] uppercase" style={{ ...muted, letterSpacing: "0.04em" }}>
        {label}
      </span>
      <span className="font-mono text-xs" style={{ color: "var(--color-text-primary)" }}>
        {children}
      </span>
    </div>
  );
}
