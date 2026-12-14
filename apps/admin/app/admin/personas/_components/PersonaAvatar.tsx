"use client";

/**
 * Round initials avatar for a persona ("SO", "FI", "ST",
 * "MK" — two-letter initials on a tinted circle). Cycles through a small
 * fixed palette of existing brand tokens (rather than an arbitrary
 * generated hue, as `UserAvatar.tsx` does for people) so a persona's color
 * stays one of the app's known accent colors.
 */

const FILL_PALETTE = [
  "var(--color-warm-authority)",
  "var(--color-info)",
  "var(--color-debug)",
  "var(--color-success)",
  "var(--color-attention)",
] as const;

function fillFor(seed: string): string {
  let hash = 0;
  for (let i = 0; i < seed.length; i++) {
    hash = (hash * 31 + seed.charCodeAt(i)) >>> 0;
  }
  return FILL_PALETTE[hash % FILL_PALETTE.length];
}

function initialsFor(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "?";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

export function PersonaAvatar({ name, size = 26 }: { name: string; size?: number }) {
  const fill = fillFor(name || "?");
  return (
    <span
      className="inline-flex shrink-0 items-center justify-center rounded-full font-mono"
      style={{
        width: size,
        height: size,
        background: `color-mix(in srgb, ${fill} 22%, transparent)`,
        // --color-text-primary, not the fill
        // (finding from the widened contrast walk — see UserAvatar.tsx's
        // own handling of the same root cause): a fill
        // colour used as literal foreground text on its OWN translucent
        // wash of itself measures well under 4.5:1 for most of this
        // palette in AT LEAST one theme (info: 3.51:1 in dark; debug/
        // success/attention/accent-text: all under 4.3:1 in light —
        // verified for every entry, both themes, computed against the
        // real composited wash, not just against bare ground).
        // --color-text-primary already flips correctly (white in dark,
        // dark ink in light) and clears >10:1 against every one of these
        // washes in both themes — the fill stays the avatar's
        // "personality" colour on the BACKGROUND only.
        color: "var(--color-text-primary)",
        fontSize: Math.max(9, Math.round(size * 0.38)),
      }}
    >
      {initialsFor(name)}
    </span>
  );
}
