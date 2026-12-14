"use client";

import { useTheme } from "@/lib/useTheme";

interface UserAvatarProps {
  userId: string;
  displayName?: string | null;
  email?: string | null;
}

/**
 * Per-user identicon fill: a deterministic hue
 * from the user's own id/name/email, rendered as `hsl(hue, 50%, L%)` with
 * `--color-text-primary` on top. `--color-text-primary` already flips
 * correctly per theme (white in dark, dark ink in light) — the bug was the
 * FILL's lightness staying fixed at 35% in both themes: white-on-35%-
 * lightness is fine in dark, but dark-ink-on-35%-lightness (still a fairly
 * dark fill) is not in light. Fixed with a per-theme lightness instead of
 * touching the text colour at all — dark keeps a medium-dark, saturated
 * fill (paired with white text); light uses a light tint of the SAME hue
 * (paired with the now-dark text). Both constants (and 50% saturation) are
 * chosen so the WORST hue in the 0-359 range still clears 4.5:1 — see
 * `UserAvatar.contrast.test.ts`, which iterates the full hue range in both
 * themes rather than spot-checking a few colours (a "looks fine on the
 * three hues checked" check would have missed hue 60 — see that test's
 * own header comment for the actual worst-case numbers).
 */
export const AVATAR_LIGHTNESS_DARK = 28;
export const AVATAR_LIGHTNESS_LIGHT = 76;
export const AVATAR_SATURATION = 50;

export function avatarFill(hue: number, resolvedTheme: "dark" | "light"): string {
  const lightness = resolvedTheme === "light" ? AVATAR_LIGHTNESS_LIGHT : AVATAR_LIGHTNESS_DARK;
  return `hsl(${hue}, ${AVATAR_SATURATION}%, ${lightness}%)`;
}

export function UserAvatar({ userId, displayName, email }: UserAvatarProps) {
  const { resolvedTheme } = useTheme();
  const seed = displayName ?? email ?? userId;
  const initials = displayName
    ? displayName
        .split(" ")
        .slice(0, 2)
        .map((w) => w[0])
        .join("")
        .toUpperCase()
    : email
      ? email.slice(0, 2).toUpperCase()
      : userId.slice(0, 2).toUpperCase();
  const hue = (seed.charCodeAt(0) * 37 + seed.charCodeAt(1)) % 360;
  return (
    <span
      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-xs font-medium text-[var(--color-text-primary)]"
      style={{ background: avatarFill(hue, resolvedTheme) }}
    >
      {initials}
    </span>
  );
}
