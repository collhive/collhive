import { TrendingDown, TrendingUp } from "lucide-react";

/**
 * MetricCard — the design's `.metric`/`.mval`/`.mlabel`/`.delta`: a mono, 28px
 * value, an uppercase muted label, and an optional trend delta pill.
 * The delta pill reuses the `--pill-wash-success`/`-error` tokens
 * added for `StatusBadge` rather than a fresh literal `color-mix()` —
 * same bug class (a same-hue wash under same-hue text fails contrast in
 * light faster than in dark; see `StatusBadge.tsx`'s own header comment)
 * would otherwise need re-solving here. Consumed for real by the Overview
 * page's metric row — `StatCard.tsx`, the admin's
 * pre-existing "value + label" card this superseded there, is deleted
 * (its one caller was that page; nothing else used it).
 *
 * `deltaColor`'s "bad" branch uses `--color-error-on-elevated`, not
 * `--color-error`: this card's own 3% wash nests the
 * delta pill's 15% wash exactly like `Card.tsx` does for the Overview's
 * activity list (`StatusBadge.tsx`'s header comment has the measured
 * numbers) — same fix, same reason.
 */
export function MetricCard({
  value,
  label,
  delta,
}: {
  value: React.ReactNode;
  label: string;
  delta?: { direction: "good" | "bad"; label: string };
}) {
  const deltaColor =
    delta?.direction === "good" ? "var(--color-success)" : "var(--color-error-on-elevated)";
  const deltaWash =
    delta?.direction === "good" ? "var(--pill-wash-success)" : "var(--pill-wash-error)";
  const DeltaIcon = delta?.direction === "good" ? TrendingUp : TrendingDown;

  return (
    <div
      className="rounded-none p-4"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        border: "1px solid var(--color-border-dark)",
      }}
    >
      <div
        className="font-mono text-[28px] font-semibold leading-none"
        style={{ color: "var(--color-text-primary)" }}
      >
        {value}
      </div>
      <div
        className="mt-2 text-[11px] font-semibold uppercase"
        style={{ letterSpacing: "0.06em", color: "var(--color-text-muted)" }}
      >
        {label}
      </div>
      {delta && (
        <div className="mt-2 flex items-center gap-2">
          <span
            className="inline-flex items-center gap-1 rounded-none px-2 py-1 text-[10px] font-semibold"
            style={{ color: deltaColor, background: deltaWash }}
          >
            <DeltaIcon size={9} />
            {delta.label}
          </span>
        </div>
      )}
    </div>
  );
}
