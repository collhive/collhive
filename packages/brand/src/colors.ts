/**
 * TypeScript mirror of packages/brand/src/tokens.css's colour tokens, for
 * JS-only contexts that cannot read CSS custom properties: apps/mobile
 * (React Native) and the Electron main process (`BrowserWindow`'s
 * `backgroundColor`). Browser contexts use the CSS variables instead.
 *
 * `colors` mirrors the DARK values (tokens.css's `:root` block);
 * `lightColors` mirrors the LIGHT values (`:root` overlaid with
 * `:root[data-theme="light"]`), key for key. apps/mobile
 * renders `colors` (dark) only until a theme switch is wired; nothing selects
 * `lightColors` yet. Values must match tokens.css exactly:
 * colors.mirror.test.ts fails on any drift in either palette (it caught
 * `textMuted` shipping #5c5c5c here after tokens.css had moved to #949494).
 */
export const colors = {
  ink: "#0d0f12",
  slate: "#1a1f28",
  stone: "#e6e6e5",
  warmAuthority: "#c8ab6b",
  sandAccent: "#e2dbc8",
  chrome: "#1a1f28",
  surface: "#1a1f28",
  surfaceElevated: "#20262f",
  accentText: "#c8ab6b",
  onAccent: "#0d0f12",
  textPrimary: "#ffffff",
  textSecondary: "#a8a8a8",
  textMuted: "#949494",
  success: "#4caf7d",
  error: "#e26565",
  errorOnElevated: "#e57373",
  warning: "#c8ab6b",
  info: "#5e90c0",
  attention: "#fb923c",
  attentionSoft: "#fed7aa",
  debug: "#a78bfa",
  debugSoft: "rgba(167, 139, 250, 0.25)",
  traceClarify: "#8ecae6",
  traceTool: "#a8b4c8",
  methodPatch: "#a78bfa",
  borderDark: "rgba(255, 255, 255, 0.35)",
  borderAccent: "rgba(200, 171, 107, 0.54)",
} as const;

/** The shape both palettes share: every brand colour key, as a string. */
export type BrandPalette = { readonly [K in keyof typeof colors]: string };

/**
 * The light palette: tokens.css's light values, under the
 * same keys as `colors`. Keys the light block does not override (the accent
 * fill, slate, the categorical colours, ...) carry the dark value, exactly as
 * the CSS cascade resolves them.
 */
export const lightColors: BrandPalette = {
  ink: "#f6f4ef",
  slate: "#1a1f28",
  stone: "#e6e6e5",
  warmAuthority: "#c8ab6b",
  sandAccent: "#e2dbc8",
  chrome: "#ebe7de",
  surface: "#fbf9f5",
  surfaceElevated: "#efece5",
  accentText: "#6f5932",
  onAccent: "#0d0f12",
  textPrimary: "#0d0f12",
  textSecondary: "#4a4a4a",
  textMuted: "#646464",
  success: "#27764a",
  error: "#c0392b",
  errorOnElevated: "#c0392b",
  warning: "#c8ab6b",
  info: "#2f6fa3",
  attention: "#bd3f0c",
  attentionSoft: "#fed7aa",
  debug: "#a78bfa",
  debugSoft: "rgba(167, 139, 250, 0.25)",
  traceClarify: "#8ecae6",
  traceTool: "#a8b4c8",
  methodPatch: "#a78bfa",
  borderDark: "rgba(13, 15, 18, 0.48)",
  borderAccent: "rgba(111, 89, 50, 0.71)",
};

/**
 * `color` (a `#rrggbb` palette value) at `alpha` opacity, as an `rgba()`
 * string: the React Native counterpart of the CSS idiom
 * `color-mix(in srgb, var(--color-x) N%, transparent)`, which RN lacks. A
 * wash written as `withAlpha(colors.warmAuthority, 0.1)` follows the token
 * (and, once the theme switch exists, the theme); the same wash spelled `rgba(200,171,107,0.1)` is
 * a hand copy that scripts/check-brand-copies.mjs rejects in apps/mobile.
 */
export function withAlpha(color: string, alpha: number): string {
  const hex = /^#([0-9a-fA-F]{6})$/.exec(color);
  if (hex === null) throw new Error(`withAlpha: expected a #rrggbb colour, got "${color}"`);
  if (!(alpha >= 0 && alpha <= 1)) throw new Error(`withAlpha: alpha must be 0..1, got ${alpha}`);
  const n = Number.parseInt(hex[1], 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

/**
 * Automation Composer palette — mirrors the
 * `--color-composer-*` custom properties in tokens.css. Separate from
 * `colors` above: a deliberately different near-black warm palette scoped
 * to the composer screen only. See the original design handoff (removed
 * 2026-09-08) §Design Tokens for the source of record.
 */
export const composerColors = {
  canvas: "#0b0a09",
  surface: "#0d0b0a",
  chrome: "#100e0c",
  card: "#191614",
  cardSelected: "#1b1712",
  field: "#141110",
  logicSurface: "#16151c",
  logicSurfaceSelected: "#1a1922",
  segmentOn: "#2f2820",
  hairline: "#221f1c",
  border: "#2a2521",
  borderStrong: "#3b352e",
  logicBorder: "#383a52",
  accentBorder: "#4a3f26",
  dangerBorder: "#4a3226",
  pathBlueBorder: "#2d4351",
  gridDot: "#1c1917",
  okBorder: "#2f4a2c",
  text: "#ebe5da",
  textSecondary: "#d4cdc2",
  textMuted: "#a89f94",
  textDim: "#968d83",
  textDim2: "#9a9187",
  textFaint: "#908780",
  textGhost: "#8a8177",
  textGhost2: "#8a8177",
  accent: "#d9b878",
  accentInk: "#1a1512",
  accentText: "#d9b878",
  pathBlue: "#5f8fa8",
  pathBlueText: "#7fa8bd",
  logic: "#8c8fb0",
  logicText: "#9d9fbd",
  logicText2: "#8183a0",
  ok: "#7fa66f",
  danger: "#c9564b",
  dangerText: "#cf7f70",
  dangerInk: "#0b0a09",
  neutralGlyph: "#c9c1b6",
} as const;
