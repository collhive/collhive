#!/usr/bin/env node

/**
 * check-brand-copies.mjs: no app keeps a hand copy of the brand tokens.
 *
 * packages/brand is the single token source: apps/admin, apps/web and
 * apps/desktop import `@collhive/brand/tokens.css`; apps/mobile and the
 * Electron main process read the TypeScript mirror `@collhive/brand/colors`
 * (pinned to tokens.css by colors.mirror.test.ts). Hand copies drift: the
 * desktop renderer's copy ("keep in sync manually") still shipped the
 * old 2.4:1 muted text and 8% borders after the brand fix landed, and
 * mobile's inline washes and hairlines did the same. This guard fails on a
 * new one.
 *
 * Scans every .css/.ts/.tsx/.js/.jsx/.cjs/.mjs file under apps/ and
 * packages/ EXCEPT packages/brand (the source itself), with comments
 * stripped (line numbers preserved), for:
 *
 *   1. "--color-* declaration": a CSS custom property named --color-...
 *      being DEFINED (`--color-ink: ...` in CSS, `"--color-ink": ...` in a
 *      style object), outside packages/brand. Reading one (`var(--color-ink)`)
 *      is the point and is never flagged.
 *   2. "brand hex literal": a #rgb, #rgba, #rrggbb or #rrggbbaa (quoted or
 *      not, in CSS, style objects or template literals) whose
 *      colour equals a value tokens.css declares for any --color-* token, in
 *      any theme. That includes a `var(--color-x, #hex)` fallback: every
 *      scanned surface loads the tokens, so the fallback is a second copy.
 *   3. "brand rgb() literal" (apps/mobile only, for now): an rgb()/rgba()
 *      whose r,g,b triple equals a brand token colour, e.g. a gold wash
 *      written as rgba(200,171,107,0.1) instead of
 *      withAlpha(colors.warmAuthority, 0.1). Mobile is already converted;
 *      packages/chat-ui, apps/web and apps/desktop's inline washes are
 *      redrawn by a later restyle, which widens this rule to them
 *      (RGB_RULE_ROOTS below). Pure black (shadows, scrims) is exempt
 *      from rules 2 and 3.
 *
 * Not scanned: test files (*.test.*, *.spec.*), e2e/ specs, build output
 * and vendored code — a test asserting a computed colour is not a copy the
 * app renders from. JSON is not scanned (apps/mobile/app.json's splash
 * colour cannot import a module; see the allowlist note in UX.md §Brand
 * Identity).
 *
 * scripts/check-brand-copies.allowlist.json lists genuine exceptions, each
 * with a `file` (repo-relative), a `contains` substring the offending line
 * must include (or "*" for the whole file) and a `reason`. An entry that
 * matches nothing is stale and fails the run.
 *
 * Usage: node scripts/check-brand-copies.mjs   (npm run lint:brand-copies)
 * Exit: 0 clean, 1 findings or stale allowlist entries.
 */

import { readdirSync, readFileSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(fileURLToPath(new URL(".", import.meta.url)), "..");
const TOKENS_CSS = join(ROOT, "packages", "brand", "src", "tokens.css");
const ALLOWLIST_PATH = join(ROOT, "scripts", "check-brand-copies.allowlist.json");

const SCAN_ROOTS = ["apps", "packages"];
const SKIP_PATHS = new Set(["packages/brand"]);
const SKIP_DIR_NAMES = new Set([
  "node_modules",
  ".next",
  ".turbo",
  ".expo",
  "dist",
  "build",
  "out",
  "coverage",
  "generated",
  "test-results",
  "e2e",
]);
const EXTENSIONS = [".css", ".ts", ".tsx", ".js", ".jsx", ".cjs", ".mjs"];
const TEST_FILE = /\.(test|spec)\.[cm]?[jt]sx?$/;
/** Where rule 3 (brand rgb() literals) applies; see the header comment. */
export const RGB_RULE_ROOTS = ["apps/mobile/"];

// ── Brand values, read from the real tokens.css ────────────────────────────

/** "#abc" / "#abcd" / "#aabbcc" / "#aabbccdd" -> "r,g,b" (alpha dropped), else null. */
export function hexToTriple(hex) {
  let h = hex.replace(/^#/, "").toLowerCase();
  if (h.length === 3 || h.length === 4) h = [...h.slice(0, 3)].map((c) => c + c).join("");
  if (h.length === 8) h = h.slice(0, 6);
  if (!/^[0-9a-f]{6}$/.test(h)) return null;
  const n = Number.parseInt(h, 16);
  return `${(n >> 16) & 255},${(n >> 8) & 255},${n & 255}`;
}

function rgbToTriple(r, g, b) {
  return `${Number(r)},${Number(g)},${Number(b)}`;
}

/** Every r,g,b triple a --color-* token is declared with, in any block. */
export function brandTriples(tokensCss) {
  const css = tokensCss.replace(/\/\*[\s\S]*?\*\//g, "");
  const triples = new Set();
  for (const m of css.matchAll(/--color-[\w-]+\s*:\s*([^;]+);/g)) {
    const value = m[1].trim();
    const hex = value.match(/^#[0-9a-fA-F]{3,8}$/);
    if (hex) {
      const t = hexToTriple(hex[0]);
      if (t) triples.add(t);
      continue;
    }
    const rgb = value.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/);
    if (rgb) triples.add(rgbToTriple(rgb[1], rgb[2], rgb[3]));
  }
  // Pure black is exempt: it is only a token as --color-border-light's 10%
  // mix, and everywhere else it is the theme-invariant shadow/scrim colour
  // (the same carve-out apps/admin/scripts/check-colors.cjs makes).
  triples.delete("0,0,0");
  return triples;
}

// ── Scanning ───────────────────────────────────────────────────────────────

/** Blanks block comments and whole-line // comments, keeping line numbers. */
export function stripComments(source) {
  const noBlocks = source.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "));
  return noBlocks
    .split("\n")
    .map((line) => (line.trimStart().startsWith("//") ? "" : line))
    .join("\n");
}

const HEX_LITERAL =
  /(?<![\w#&])#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{4}|[0-9a-fA-F]{3})(?![\w-])/g;

/**
 * The rule names one line breaks. `rel` is the repo-relative path (decides
 * whether rule 3 applies); `triples` is brandTriples(tokens.css).
 */
export function findInLine(line, rel, triples) {
  const out = [];
  if (/--color-[\w-]+["'`]?\s*:/.test(line)) out.push("--color-* declaration");
  // Every hex length CSS accepts (#rgb, #rgba, #rrggbb, #rrggbbaa), quoted or
  // not, so `border-color: #FFF;` in a .css file or a styled template literal
  // is caught as well as `"#ffffff"` in a style object. Short forms expand
  // before matching. Prose such as an issue reference cannot collide:
  // a brand colour's short form needs letters (in practice only #fff, since
  // pure black is exempt).
  for (const m of line.matchAll(HEX_LITERAL)) {
    if (triples.has(hexToTriple(m[0]))) out.push(`brand hex literal ${m[0]}`);
  }
  if (RGB_RULE_ROOTS.some((root) => rel.startsWith(root))) {
    for (const m of line.matchAll(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/g)) {
      if (triples.has(rgbToTriple(m[1], m[2], m[3]))) out.push(`brand rgb() literal ${m[0]})`);
    }
  }
  return out;
}

function walk(dir, files) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    const rel = relative(ROOT, full).split(sep).join("/");
    if (entry.isDirectory()) {
      if (SKIP_DIR_NAMES.has(entry.name) || SKIP_PATHS.has(rel)) continue;
      walk(full, files);
    } else if (
      entry.isFile() &&
      EXTENSIONS.some((ext) => entry.name.endsWith(ext)) &&
      !TEST_FILE.test(entry.name) &&
      !entry.name.endsWith(".d.ts")
    ) {
      files.push(rel);
    }
  }
  return files;
}

/** Scans the tree; returns { findings, stale, fileCount, allowlist }. */
export function scan({ root = ROOT, allowlist = loadAllowlist() } = {}) {
  const triples = brandTriples(readFileSync(TOKENS_CSS, "utf-8"));
  const files = SCAN_ROOTS.flatMap((d) => walk(join(root, d), []));
  const hits = new Set();
  const findings = [];
  for (const rel of files) {
    const lines = stripComments(readFileSync(join(root, rel), "utf-8")).split("\n");
    lines.forEach((line, i) => {
      for (const rule of findInLine(line, rel, triples)) {
        const entry = allowlist.findIndex(
          (a) => a.file === rel && (a.contains === "*" || line.includes(a.contains))
        );
        if (entry !== -1) {
          hits.add(entry);
          continue;
        }
        findings.push({ file: rel, line: i + 1, rule, snippet: line.trim() });
      }
    });
  }
  const stale = allowlist.filter((_, i) => !hits.has(i));
  return { findings, stale, fileCount: files.length, allowlist };
}

export function loadAllowlist() {
  return JSON.parse(readFileSync(ALLOWLIST_PATH, "utf-8"));
}

function main() {
  const { findings, stale, fileCount, allowlist } = scan();
  for (const f of findings) {
    console.error(`  ${f.file}:${f.line}  [${f.rule}]\n    ${f.snippet}`);
  }
  if (findings.length > 0) {
    console.error(
      `\ncheck-brand-copies: ${findings.length} hand copy/copies of brand tokens found.\n` +
        "Read the token instead: var(--color-...) in CSS/JSX, or `colors`/`withAlpha` from " +
        "@collhive/brand/colors in React Native. A genuine exception goes in " +
        "scripts/check-brand-copies.allowlist.json with a reason.\n"
    );
  }
  for (const a of stale)
    console.error(`  stale allowlist entry: ${a.file} (contains: ${a.contains})`);
  if (findings.length > 0 || stale.length > 0) {
    process.exitCode = 1;
    return;
  }
  console.log(
    `check-brand-copies: 0 findings (${fileCount} files scanned, ${allowlist.length} allowlist entries all in use).`
  );
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  main();
}
