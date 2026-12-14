/**
 * Iterates the FULL hue range — not a few
 * spot-checked colours. A three-hue smoke test would have missed the
 * actual worst case here (hue 60, a yellow-brown, at the pre-fix 35%
 * dark-theme lightness: 3.85:1, below the 4.5 AA floor — a REAL pre-
 * existing dark-theme bug that this test now pins shut in both themes).
 *
 * Same WCAG 2.2 relative-luminance/contrast-ratio formula as
 * packages/brand/src/tokens.contrast.test.ts and
 * apps/admin/e2e/contrast.spec.ts's own DOM walk — reimplemented here
 * (not imported) because this is the one place an HSL fill needs
 * converting to RGB first, which those two never have to do.
 */
import { describe, expect, it } from "vitest";
import {
  AVATAR_LIGHTNESS_DARK,
  AVATAR_LIGHTNESS_LIGHT,
  AVATAR_SATURATION,
  avatarFill,
} from "./UserAvatar";

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  s /= 100;
  l /= 100;
  const k = (n: number) => (n + h / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
  return [Math.round(f(0) * 255), Math.round(f(8) * 255), Math.round(f(4) * 255)];
}

function relativeLuminance([r, g, b]: [number, number, number]): number {
  const srgb = [r, g, b].map((v) => {
    const n = v / 255;
    return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * srgb[0] + 0.7152 * srgb[1] + 0.0722 * srgb[2];
}

function contrastRatio(a: [number, number, number], b: [number, number, number]): number {
  const l1 = relativeLuminance(a);
  const l2 = relativeLuminance(b);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function parseHsl(css: string): [number, number, number] {
  const m = css.match(/hsl\(([\d.]+),\s*([\d.]+)%,\s*([\d.]+)%\)/);
  if (!m) throw new Error(`not an hsl() string: ${css}`);
  return hslToRgb(Number(m[1]), Number(m[2]), Number(m[3]));
}

const WHITE: [number, number, number] = [255, 255, 255];
// --color-text-primary's LIGHT-theme value (#0d0f12 — dark ink; NOT
// --color-ink, which is the GROUND colour and flips the other way).
const INK_LIGHT: [number, number, number] = [0x0d, 0x0f, 0x12];

describe("UserAvatar fill vs. --color-text-primary clears 4.5:1 for every hue, both themes", () => {
  it(`dark theme (fill lightness ${AVATAR_LIGHTNESS_DARK}%, saturation ${AVATAR_SATURATION}%, white text)`, () => {
    const failures: { hue: number; ratio: number }[] = [];
    for (let hue = 0; hue < 360; hue++) {
      const fillRgb = parseHsl(avatarFill(hue, "dark"));
      // Dark theme's --color-text-primary is white (see WHITE above), not ink.
      const ratio = contrastRatio(fillRgb, WHITE);
      if (ratio < 4.5) failures.push({ hue, ratio: Math.round(ratio * 100) / 100 });
    }
    expect(
      failures,
      `${failures.length} hue(s) fail 4.5:1: ${JSON.stringify(failures.slice(0, 10))}`
    ).toEqual([]);
  });

  it(`light theme (fill lightness ${AVATAR_LIGHTNESS_LIGHT}%, saturation ${AVATAR_SATURATION}%, dark-ink text)`, () => {
    const failures: { hue: number; ratio: number }[] = [];
    for (let hue = 0; hue < 360; hue++) {
      const fillRgb = parseHsl(avatarFill(hue, "light"));
      const ratio = contrastRatio(fillRgb, INK_LIGHT);
      if (ratio < 4.5) failures.push({ hue, ratio: Math.round(ratio * 100) / 100 });
    }
    expect(
      failures,
      `${failures.length} hue(s) fail 4.5:1: ${JSON.stringify(failures.slice(0, 10))}`
    ).toEqual([]);
  });
});
