"use client";

import { percentOf } from "@/lib/runningSandboxes";

/** One labelled usage bar: "used of limit" text over a thin bar, with a screen-reader `<meter>`. */
export function SandboxMeter({
  label,
  used,
  limit,
  text,
  hint,
}: {
  label: string;
  used: number;
  limit: number;
  text: string;
  hint?: string;
}) {
  const percent = percentOf(used, limit);
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <span
          className="text-[11px] font-semibold uppercase"
          style={{ color: "var(--color-text-muted)" }}
        >
          {label}
        </span>
        <span className="font-mono text-xs" style={{ color: "var(--color-text-primary)" }}>
          {text}
        </span>
      </div>
      {/* The accessible reading; the bar below is decoration. */}
      <meter
        className="sr-only"
        aria-label={label}
        min={0}
        max={100}
        value={Math.round(percent)}
        aria-valuetext={text}
      />
      <div
        aria-hidden="true"
        className="h-1.5 w-full rounded-none"
        style={{ background: "color-mix(in srgb, var(--color-text-primary) 10%, transparent)" }}
      >
        <div
          className="h-full rounded-none"
          style={{ width: `${percent}%`, background: "var(--color-warm-authority)" }}
        />
      </div>
      {hint && (
        <span className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
          {hint}
        </span>
      )}
    </div>
  );
}
