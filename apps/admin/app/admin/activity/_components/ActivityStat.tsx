"use client";

const muted = { color: "var(--color-text-muted)" } as const;

/** One labelled number in the totals strip. */
export function ActivityStat({
  label,
  value,
  testId,
}: {
  label: string;
  value: string;
  testId: string;
}) {
  return (
    <div className="flex flex-col gap-0.5" data-testid={testId}>
      <span className="text-[11px] uppercase" style={{ ...muted, letterSpacing: "0.04em" }}>
        {label}
      </span>
      <span className="font-mono text-lg" style={{ color: "var(--color-text-primary)" }}>
        {value}
      </span>
    </div>
  );
}
