// Sync gate for the hand-maintained TypeScript/CJS mirrors of tokens.css's
// dark palette and its light
// palette (`lightColors`). `colors.ts`'s own header comment
// says "Keep in sync manually — values must match the CSS custom
// properties exactly", but nothing enforced that until this test: a
// tokens.css fix (--color-text-muted #5c5c5c -> #949494) shipped without
// updating this mirror, so apps/mobile (28+ call sites of
// `colors.textMuted`) kept shipping the failing 2.9:1 value on unchanged.
//
// Parses the REAL `:root` declarations out of tokens.css (not a
// hand-copied snapshot) and asserts every key `colors` (colors.ts) and its
// generated `colors.cjs` counterpart declares matches the dark value of
// the correspondingly-named `--color-<kebab-case>` custom property.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { colors, composerColors, lightColors, withAlpha } from "./colors";

const __dirname = dirname(fileURLToPath(import.meta.url));

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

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

const tokensCssSource = readFileSync(join(__dirname, "tokens.css"), "utf-8");
const cleanedCss = stripComments(tokensCssSource);
const darkDecls = parseDeclarations(extractBlock(cleanedCss, ":root"));
const lightOverrideDecls = parseDeclarations(extractBlock(cleanedCss, ':root[data-theme="light"]'));
// What the cascade resolves under data-theme="light": :root, then the override.
const lightDecls: Record<string, string> = { ...darkDecls, ...lightOverrideDecls };

/** camelCase (with an optional trailing digit, e.g. "textDim2") -> kebab-case,
 * e.g. "warmAuthority" -> "warm-authority", "textDim2" -> "text-dim-2". */
function toKebab(key: string): string {
  return key.replace(/([a-z])([A-Z0-9])/g, "$1-$2").toLowerCase();
}

/** camelCase key -> the tokens.css custom property that mirrors it, e.g.
 * "warmAuthority" -> "--color-warm-authority", "textMuted" -> "--color-text-muted". */
function cssVarFor(key: string): string {
  return `--color-${toKebab(key)}`;
}

/** Same, for the `--color-composer-*` properties `composerColors` mirrors,
 * e.g. "cardSelected" -> "--color-composer-card-selected". */
function composerCssVarFor(key: string): string {
  return `--color-composer-${toKebab(key)}`;
}

const colorsRequire = createRequire(import.meta.url);
// The published require() entry point (package.json's "./colors" export's
// "require" condition) — deliberately not a re-import of colors.ts, so a
// hand-edit that touches only one of the two files is caught.
// biome-ignore lint/suspicious/noExplicitAny: colors.cjs is plain CommonJS with no type declarations.
const colorsCjs: any = colorsRequire("../colors.cjs");

describe("packages/brand: colors.ts mirrors tokens.css's dark values", () => {
  // The title's SECOND %s is the CSS var name (`cssVarFor(key)`), not the
  // value being asserted — passing `[key, cssVar, value]` (not `[key,
  // value]`) avoids a cosmetic bug: titles used to read e.g.
  // "colors.slate matches --color-#1a1f28 in tokens.css's :root" (the
  // hex VALUE where the var name belongs), since the two-arg tuple's
  // second position, `value`, was fed straight to the title's second
  // `%s`. The extra tuple element doesn't change what the test body
  // asserts, only what the title displays.
  it.each(
    Object.entries(colors).map(([key, value]) => [key, cssVarFor(key), value] as const)
  )("colors.%s matches %s in tokens.css's :root", (_key, cssVar, value) => {
    expect(darkDecls[cssVar], `tokens.css has no declaration for ${cssVar}`).toBeDefined();
    expect(value).toBe(darkDecls[cssVar]);
  });

  // The sweep
  // above only ever covered `colors`, never `composerColors` (the
  // separate `--color-composer-*` mirror in the same file) — so a drift
  // there would go undetected. Same mechanism, `--color-composer-`
  // prefixed vars instead of `--color-`.
  it.each(
    Object.entries(composerColors).map(
      ([key, value]) => [key, composerCssVarFor(key), value] as const
    )
  )("composerColors.%s matches %s in tokens.css's :root", (_key, cssVar, value) => {
    expect(darkDecls[cssVar], `tokens.css has no declaration for ${cssVar}`).toBeDefined();
    expect(value).toBe(darkDecls[cssVar]);
  });

  // colors.cjs is what require("@collhive/brand/colors") resolves to (the
  // Electron main process; any bundler that picks the "require" condition).
  // It was once allowed to omit keys, so a consumer resolving
  // it could read `undefined` for a colour colors.ts had; now every export
  // must match colors.ts exactly.
  it("colors.cjs (the require() entry point) exports exactly what colors.ts does", () => {
    expect(colorsCjs.colors).toEqual(colors);
    expect(colorsCjs.lightColors).toEqual(lightColors);
    expect(colorsCjs.composerColors).toEqual(composerColors);
    expect(colorsCjs.withAlpha(colors.warmAuthority, 0.25)).toBe(
      withAlpha(colors.warmAuthority, 0.25)
    );
  });
});

describe("packages/brand: lightColors mirrors tokens.css's light values", () => {
  it.each(
    Object.entries(lightColors).map(([key, value]) => [key, cssVarFor(key), value] as const)
  )('lightColors.%s matches %s under :root[data-theme="light"]', (_key, cssVar, value) => {
    expect(lightDecls[cssVar], `tokens.css has no declaration for ${cssVar}`).toBeDefined();
    expect(value).toBe(lightDecls[cssVar]);
  });

  it("carries exactly the same keys as the dark `colors` palette", () => {
    expect(Object.keys(lightColors).sort()).toEqual(Object.keys(colors).sort());
  });

  it("covers every colour the light block overrides, so a new light override cannot skip mobile", () => {
    const mirrored = new Set(Object.keys(lightColors).map(cssVarFor));
    // The `--color-composer-*` light values are web-only: nothing
    // consumes `composerColors` (apps/mobile and the Electron main process read
    // `colors`/`lightColors` only), so the composer overrides are not mirrored
    // here and instead are held to their own check below.
    const missing = Object.keys(lightOverrideDecls).filter(
      (cssVar) => !cssVar.startsWith("--color-composer-") && !mirrored.has(cssVar)
    );
    expect(missing).toEqual([]);
  });

  it("gives every --color-composer-* property a light override in BOTH light blocks", () => {
    // A composer token with no override would keep its dark value in the light
    // theme (the whole composer stayed dark once) - a new one must not skip it.
    const composerVars = Object.keys(darkDecls).filter((v) => v.startsWith("--color-composer-"));
    expect(composerVars.length).toBeGreaterThan(0);
    const systemDecls = parseDeclarations(extractBlock(cleanedCss, ':root[data-theme="system"]'));
    expect(composerVars.filter((v) => !(v in lightOverrideDecls))).toEqual([]);
    expect(composerVars.filter((v) => !(v in systemDecls))).toEqual([]);
  });
});

describe("withAlpha", () => {
  it("spells a palette hex at an alpha as rgba()", () => {
    expect(withAlpha(colors.warmAuthority, 0.1)).toBe("rgba(200, 171, 107, 0.1)");
    expect(withAlpha(colors.textPrimary, 0.08)).toBe("rgba(255, 255, 255, 0.08)");
  });

  it("refuses a value that is not #rrggbb, or an alpha outside 0..1", () => {
    expect(() => withAlpha(colors.borderDark, 0.5)).toThrow(/#rrggbb/);
    expect(() => withAlpha(colors.ink, 1.5)).toThrow(/alpha/);
  });
});
