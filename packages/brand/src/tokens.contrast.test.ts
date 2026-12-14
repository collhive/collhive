// WCAG contrast gate for the brand token pairs (every pair gated). Parses the REAL declarations out of
// tokens.css (not a hand-copied snapshot of the values, so this test rots
// loudly instead of silently the moment a token value drifts from what's
// actually shipped) and computes the contrast ratio for every pair the
// token audit covers — text
// primary/secondary/muted on ground/surface/chrome/elevated; accent-text on
// ground/surface/chrome; on-accent on the accent fill; the four status
// colours and error-on-elevated on ground/surface/elevated; border-dark and
// border-accent as UI borders on ground/surface/chrome/elevated — in BOTH
// the dark (:root) and light (:root[data-theme="light"]) themes. Fails
// below 4.5:1 for text pairs, 3:1 for UI-border pairs, with no exemptions:
// A later change raised --color-border-accent (until then reclassified as
// decorative and ungated) and the dark --color-error and
// --color-info (until then ungated on elevated, 4.24/4.45:1) so every pair
// clears its floor. tokens.css's comment on each token records the old ->
// new values and ratios.
//
// The bubble tails of shape A get their own named assertions at the
// end of this file, so a token edit that makes them vanish fails by name.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const __dirname = dirname(fileURLToPath(import.meta.url));
const TOKENS_CSS_PATH = join(__dirname, "tokens.css");
const tokensCssSource = readFileSync(TOKENS_CSS_PATH, "utf-8");

// ── CSS parsing (real declarations, not hand-copied literals) ──────────────

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

/** Parses `--name: value;` declarations out of one rule body (comments already stripped). */
function parseDeclarations(body: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const raw of body.split(";")) {
    const line = raw.trim();
    if (!line) continue;
    const m = line.match(/^(--[\w-]+)\s*:\s*(.+)$/);
    if (!m) continue;
    out[m[1]] = m[2].trim();
  }
  return out;
}

/** Extracts the body of the first rule whose selector is exactly `selector`. */
function extractBlock(css: string, selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(`${escaped}\\s*\\{`).exec(css);
  if (match === null || match.index === undefined) {
    throw new Error(`tokens.css: selector not found: ${selector}`);
  }
  const start = match.index + match[0].length;
  const end = css.indexOf("}", start);
  if (end === -1) throw new Error(`tokens.css: unterminated block for ${selector}`);
  return css.slice(start, end);
}

const cleaned = stripComments(tokensCssSource);

const darkDecls = parseDeclarations(extractBlock(cleaned, ":root"));
const lightOverrideDecls = parseDeclarations(extractBlock(cleaned, ':root[data-theme="light"]'));
const systemMediaDecls = parseDeclarations(extractBlock(cleaned, ':root[data-theme="system"]'));

const lightDecls: Record<string, string> = { ...darkDecls, ...lightOverrideDecls };

describe("tokens.css: system media-query block stays in sync with the light block", () => {
  it("declares exactly the same properties with exactly the same values", () => {
    expect(systemMediaDecls).toEqual(lightOverrideDecls);
  });
});

// ── Color math (sRGB, WCAG relative luminance — same model the browser
//    actually paints with: alpha compositing is a plain linear blend of the
//    sRGB channel bytes, not a gamma-corrected blend) ─────────────────────

interface Rgba {
  r: number;
  g: number;
  b: number;
  a: number;
}

function parseColor(value: string): Rgba {
  const hex = value.match(/^#([0-9a-fA-F]{6})$/);
  if (hex) {
    const n = Number.parseInt(hex[1], 16);
    return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255, a: 1 };
  }
  const rgba = value.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)$/);
  if (rgba) {
    return {
      r: Number(rgba[1]),
      g: Number(rgba[2]),
      b: Number(rgba[3]),
      a: rgba[4] === undefined ? 1 : Number(rgba[4]),
    };
  }
  throw new Error(`tokens.contrast.test: unparseable color "${value}"`);
}

/** Composites `fg` (possibly translucent) over the opaque `bg`, sRGB-linear. */
function compositeOver(fg: Rgba, bg: Rgba): Rgba {
  if (fg.a >= 1) return fg;
  return {
    r: fg.r * fg.a + bg.r * (1 - fg.a),
    g: fg.g * fg.a + bg.g * (1 - fg.a),
    b: fg.b * fg.a + bg.b * (1 - fg.a),
    a: 1,
  };
}

function channelLuminance(c8: number): number {
  const c = c8 / 255;
  return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
}

function relativeLuminance({ r, g, b }: Rgba): number {
  return 0.2126 * channelLuminance(r) + 0.7152 * channelLuminance(g) + 0.0722 * channelLuminance(b);
}

/** WCAG contrast ratio between two OPAQUE colors (already composited, if needed). */
function contrastRatio(a: Rgba, b: Rgba): number {
  const l1 = relativeLuminance(a);
  const l2 = relativeLuminance(b);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

/** Splits `a, b` on the top-level commas only (a nested rgba(...)/var(...) keeps its own). */
function splitTopLevel(value: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < value.length; i++) {
    if (value[i] === "(") depth++;
    else if (value[i] === ")") depth--;
    else if (value[i] === "," && depth === 0) {
      parts.push(value.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(value.slice(start).trim());
  return parts;
}

/** Resolves a declaration to a colour: a hex/rgba literal, `var(--x)` (looked up in
 * `decls`), or `color-mix(in srgb, A p%, B | transparent)` - the three forms the
 * light composer block is written in. */
function resolveColor(decls: Record<string, string>, value: string): Rgba {
  const v = value.trim();
  const ref = v.match(/^var\((--[\w-]+)\)$/);
  if (ref) {
    const target = decls[ref[1]];
    if (target === undefined) throw new Error(`tokens.contrast.test: ${ref[1]} is not declared`);
    return resolveColor(decls, target);
  }
  const mix = v.match(/^color-mix\(in srgb,(.+)\)$/);
  if (mix) {
    const [first, second] = splitTopLevel(mix[1]);
    const pct = first.match(/^(.*)\s+([\d.]+)%$/);
    if (!pct) throw new Error(`tokens.contrast.test: unparseable color-mix "${v}"`);
    const p = Number(pct[2]) / 100;
    const a = resolveColor(decls, pct[1]);
    if (second === "transparent") return { ...a, a: a.a * p };
    const b = resolveColor(decls, second);
    return {
      r: a.r * p + b.r * (1 - p),
      g: a.g * p + b.g * (1 - p),
      b: a.b * p + b.b * (1 - p),
      a: 1,
    };
  }
  return parseColor(v);
}

/** Contrast of `fgToken` against `bgToken`, compositing `fgToken` over `bgToken` first if translucent. */
function pairRatio(decls: Record<string, string>, fgToken: string, bgToken: string): number {
  const bg = resolveColor(decls, decls[bgToken]);
  const fgRaw = resolveColor(decls, decls[fgToken]);
  const fg = compositeOver(fgRaw, bg);
  return contrastRatio(fg, bg);
}

// ── The pairs ──────────────────────────────────

const TEXT_FLOOR = 4.5;
const UI_FLOOR = 3;

type Kind = "text" | "ui";

interface PairSpec {
  label: string;
  fg: string;
  bg: string;
  kind: Kind;
}

const BACKGROUNDS = [
  "--color-ink",
  "--color-surface",
  "--color-chrome",
  "--color-surface-elevated",
] as const;
const BG_LABEL: Record<string, string> = {
  "--color-ink": "ground",
  "--color-surface": "surface",
  "--color-chrome": "chrome",
  "--color-surface-elevated": "elevated",
};

function pairsOn(
  fg: string,
  fgLabel: string,
  backgrounds: readonly string[],
  kind: Kind
): PairSpec[] {
  return backgrounds.map((bg) => ({ label: `${fgLabel} / ${BG_LABEL[bg]}`, fg, bg, kind }));
}

const COMPOSER_FILLS = [
  "--color-composer-canvas",
  "--color-composer-surface",
  "--color-composer-chrome",
  "--color-composer-card",
  "--color-composer-card-selected",
  "--color-composer-field",
  "--color-composer-logic-surface",
  "--color-composer-logic-surface-selected",
] as const;
for (const fill of COMPOSER_FILLS) BG_LABEL[fill] = fill.replace("--color-composer-", "");
BG_LABEL["--color-composer-segment-on"] = "segment-on";
const COMPOSER_TEXT = [
  "text",
  "text-secondary",
  "text-muted",
  "text-dim",
  "text-dim-2",
  "text-dim-3",
  "text-faint",
  "text-ghost",
  "text-ghost-2",
  "accent-text",
  "path-blue-text",
  "logic-text",
  "logic-text-2",
  "danger-text",
  "ok",
] as const;

const STATUS_BACKGROUNDS = ["--color-ink", "--color-surface", "--color-surface-elevated"] as const;

const PAIR_SPECS: PairSpec[] = [
  ...pairsOn("--color-text-primary", "text-primary", BACKGROUNDS, "text"),
  ...pairsOn("--color-text-secondary", "text-secondary", BACKGROUNDS, "text"),
  ...pairsOn("--color-text-muted", "text-muted", BACKGROUNDS, "text"),
  ...pairsOn(
    "--color-accent-text",
    "accent-text",
    ["--color-ink", "--color-surface", "--color-chrome"],
    "text"
  ),
  {
    label: "on-accent / accent fill",
    fg: "--color-on-accent",
    bg: "--color-warm-authority",
    kind: "text",
  },
  // The four status colours as text. Dark error/info on elevated were
  // exempted here (4.24/4.45:1) until a later change raised both tokens.
  ...pairsOn("--color-success", "success", STATUS_BACKGROUNDS, "text"),
  ...pairsOn("--color-error", "error", STATUS_BACKGROUNDS, "text"),
  ...pairsOn("--color-attention", "attention", STATUS_BACKGROUNDS, "text"),
  ...pairsOn("--color-info", "info", STATUS_BACKGROUNDS, "text"),
  // --color-error-on-elevated : ConfirmModal's danger text and the error
  // variants of StatusBadge/Pill/MetricCard paint it as text on elevated,
  // and over their own washes on ground and surface.
  ...pairsOn("--color-error-on-elevated", "error-on-elevated", STATUS_BACKGROUNDS, "text"),
  // UI borders (WCAG 2.2 SC 1.4.11), on every background they border.
  ...pairsOn("--color-border-dark", "border-dark", BACKGROUNDS, "ui"),
  ...pairsOn("--color-border-accent", "border-accent", BACKGROUNDS, "ui"),
  // The automation composer's own palette: every text token on
  // every fill the composer paints text over. --color-composer-segment-on (the
  // lit view-switch segment) only ever holds --color-composer-text, so only that
  // pair is gated there.
  ...COMPOSER_TEXT.flatMap((t) =>
    pairsOn(`--color-composer-${t}`, `composer-${t}`, COMPOSER_FILLS, "text")
  ),
  ...pairsOn("--color-composer-text", "composer-text", ["--color-composer-segment-on"], "text"),
  {
    label: "composer-danger-ink / danger fill",
    fg: "--color-composer-danger-ink",
    bg: "--color-composer-danger",
    kind: "text",
  },
  {
    label: "composer-accent-ink / accent fill",
    fg: "--color-composer-accent-ink",
    bg: "--color-composer-accent",
    kind: "text",
  },
];

interface Row {
  theme: "dark" | "light";
  label: string;
  /** Unrounded: the floor comparison must not pass on a rounding (2.996 -> "3.00"). */
  ratio: number;
  floor: number;
}

function buildRows(theme: "dark" | "light", decls: Record<string, string>): Row[] {
  return PAIR_SPECS.map((spec) => ({
    theme,
    label: spec.label,
    ratio: pairRatio(decls, spec.fg, spec.bg),
    floor: spec.kind === "text" ? TEXT_FLOOR : UI_FLOOR,
  }));
}

const darkRows = buildRows("dark", darkDecls);
const lightRows = buildRows("light", lightDecls);

function printTable(rows: Row[]): void {
  const header = `${"Theme".padEnd(6)} ${"Pair".padEnd(30)} ${"Ratio".padEnd(7)} ${"Floor".padEnd(6)} Result`;
  const lines = rows.map(
    (r) =>
      `${r.theme.padEnd(6)} ${r.label.padEnd(30)} ${r.ratio.toFixed(2).padEnd(7)} ${r.floor.toFixed(1).padEnd(6)} ${r.ratio >= r.floor ? "PASS" : "FAIL"}`
  );
  // eslint-disable-next-line no-console
  console.log(["", header, "-".repeat(header.length), ...lines, ""].join("\n"));
}

describe("tokens.css contrast", () => {
  it("prints the full contrast table for both themes", () => {
    printTable([...darkRows, ...lightRows]);
    expect(darkRows.length).toBeGreaterThan(0);
  });

  it.each(
    darkRows.map((r) => [r.label, r] as const)
  )("dark: %s clears its AA floor", (_label, row) => {
    expect(row.ratio).toBeGreaterThanOrEqual(row.floor);
  });

  it.each(
    lightRows.map((r) => [r.label, r] as const)
  )("light: %s clears its AA floor", (_label, row) => {
    expect(row.ratio).toBeGreaterThanOrEqual(row.floor);
  });
});

// ── Bubble tails (shape A) ───────────────────────────────────────────
// the chat design draws each tail's outline as
// `linear-gradient(<border>, <border>), var(--color-ink)` — the bubble's own
// border token over --color-ink — on the thread's --color-ink ground, so the
// tail is visible exactly when that composite clears 3:1 against ink. The
// user bubble's tail uses --color-border-accent, the assistant bubble's
// --color-border-dark. Before the fix the user tail measured 2.32:1 in dark and
// 1.30:1 in light (barely visible there).
describe("bubble tails (shape A) are visible against the thread ground", () => {
  it.each([
    ["dark", "user tail (border-accent)", darkDecls, "--color-border-accent"],
    ["dark", "assistant tail (border-dark)", darkDecls, "--color-border-dark"],
    ["light", "user tail (border-accent)", lightDecls, "--color-border-accent"],
    ["light", "assistant tail (border-dark)", lightDecls, "--color-border-dark"],
  ] as const)("%s: %s clears 3:1 on --color-ink", (_theme, _label, decls, token) => {
    expect(pairRatio(decls, token, "--color-ink")).toBeGreaterThanOrEqual(UI_FLOOR);
  });
});

// ── The composer's dimmer greys step down, distinctly ───────
describe("composer dim greys keep a strict dim > faint > ghost brightness order (dark)", () => {
  const lum = (token: string) => relativeLuminance(resolveColor(darkDecls, darkDecls[token]));
  it("dim-2 > dim > faint > ghost, no two equal", () => {
    const order = [
      "--color-composer-text-dim-2",
      "--color-composer-text-dim",
      "--color-composer-text-faint",
      "--color-composer-text-ghost",
    ];
    for (let i = 1; i < order.length; i++) {
      expect(lum(order[i - 1]), `${order[i - 1]} vs ${order[i]}`).toBeGreaterThan(lum(order[i]));
    }
  });
});
