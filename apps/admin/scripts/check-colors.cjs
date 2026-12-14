#!/usr/bin/env node
/**
 * Colour-token guard rail ("token sweep" guard rail (c);
 * scope widened).
 *
 * Fails on any of the forbidden raw-colour classes/literals under the
 * WHOLE `apps/admin` source tree (`app`, `lib`, `components`, `hooks`,
 * `test-support`, and root-level config files — `e2e` is the one
 * directory this deliberately never scans, since its specs are a
 * different kind of code with their own typecheck gate; `scripts` is
 * also skipped — see the SKIP_DIRS comment below for why), across every
 * file type that can carry colour: `.ts`, `.tsx`, `.css`, `.cjs`, `.mjs`,
 * `.js`. The original version of this script only walked `app`/`lib` and
 * only `.ts`/`.tsx` — that gap is exactly how `apps/admin/components/
 * auth-config/AuthConfigSection.tsx` (a real component, just not under
 * `app` or `lib`) and `apps/admin/app/globals.css` (a real file, just not
 * `.ts`/`.tsx`) shipped with the same violations this lint exists to
 * catch, undetected.
 *
 * Forbidden: `--color-slate` (the old, app-local Tailwind exposure —
 * retired in globals.css; the underlying packages/brand token still
 * exists for other consumers, only this app's OWN direct references to
 * it are forbidden), ANY Tailwind default-palette colour utility
 * (`bg-slate-500`, `text-zinc-600`, `border-red-400`, ... — every hue
 * Tailwind ships, at any shade, on any of the colour-bearing utility
 * prefixes; this app has exactly one palette, packages/brand's tokens),
 * `text-white`/`bg-white`/`border-white(/N)?`, a literal 6- or 3-digit
 * hex colour, a literal `hsl()`/`hsla()` colour, a literal `rgb()`/
 * `rgba()` colour (pure black is exempt unconditionally — decorative
 * shadows/scrims), or a bare CSS colour-keyword literal (`"white"`, `"gray"`,
 * ...) as a style value. Every colour must come from a `packages/brand`
 * token (`var(--color-...)` or a `color-mix()` against one) instead, so
 * both themes stay in sync automatically.
 *
 * `check-colors.allowlist.json` (same directory) lists the handful of
 * legitimate exceptions — each with a `file` (relative to `apps/admin`),
 * a `contains` substring that must appear on the offending line (or the
 * literal string `"*"` to exempt every finding in that file), and a
 * `reason`. An allowlist entry that matches no finding at all is stale —
 * this script fails loudly on that too, so the allowlist can't silently
 * outlive the code it was written for.
 *
 * Comments are stripped before matching (both `/* ... *\/` blocks and
 * whole-line `//` comments) so documentation that MENTIONS an old
 * hard-coded value (e.g. "this used to be #5C5C5C") doesn't itself read
 * as a violation — see AgentPanel.tsx/ConfirmPrompt.tsx's own header
 * comments for exactly this case. Line numbers are preserved through the
 * strip (matched spans are blanked, not deleted) so findings still point
 * at a real line.
 *
 * Usage: `node apps/admin/scripts/check-colors.cjs` (wired as
 * `npm run lint:colors` in apps/admin/package.json).
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");

const ADMIN_ROOT = path.resolve(__dirname, "..");
const ALLOWLIST_PATH = path.join(__dirname, "check-colors.allowlist.json");
const SCAN_EXTENSIONS = [".ts", ".tsx", ".css", ".cjs", ".mjs", ".js"];

// Directories never scanned, each for a distinct reason:
//   node_modules, .next, .turbo, test-results — build artefacts/vendored
//     code, not this app's own source.
//   e2e       — a different kind of code (Playwright specs) with its own
//               typecheck gate (`npm run typecheck:e2e`); explicitly out
//               of this lint's scope.
//   scripts   — THIS script's own directory. check-colors.cjs's source
//               necessarily contains the literal strings/patterns it's
//               matching against (e.g. the word "white" inside the CSS-
//               keyword regex below), and check-colors.allowlist.json
//               contains literal `contains` substrings like "#C8AB6B" —
//               scanning either would make the lint fail on itself.
const SKIP_DIRS = new Set(["node_modules", ".next", ".turbo", "test-results", "e2e", "scripts"]);

/** @type {{file: string, contains: string, reason: string}[]} */
const allowlist = JSON.parse(fs.readFileSync(ALLOWLIST_PATH, "utf-8"));
const allowlistHits = new Set(); // indices of allowlist entries that matched >=1 finding

function walk(dir, out) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      walk(full, out);
    } else if (entry.isFile() && SCAN_EXTENSIONS.some((ext) => full.endsWith(ext))) {
      out.push(full);
    }
  }
  return out;
}

/** Strips `/* *\/` block comments and whole-line `//` comments, preserving
 * line numbers (blanks matched spans rather than removing them). */
function stripComments(source) {
  let out = source.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "));
  out = out
    .split("\n")
    .map((line) => (line.trimStart().startsWith("//") ? "" : line))
    .join("\n");
  return out;
}

// Tailwind v4's full default colour palette (every hue it ships, minus
// the bare "white"/"black" keywords, which get their own dedicated rules
// below since they're not part of this numbered-shade family). This app
// has exactly one palette — packages/brand's tokens — so ANY of these on
// a colour-bearing utility prefix is forbidden, at any shade.
const TAILWIND_PALETTE_HUES = [
  "slate",
  "gray",
  "zinc",
  "neutral",
  "stone",
  "red",
  "orange",
  "amber",
  "yellow",
  "lime",
  "green",
  "emerald",
  "teal",
  "cyan",
  "sky",
  "blue",
  "indigo",
  "violet",
  "purple",
  "fuchsia",
  "pink",
  "rose",
].join("|");
const COLOR_UTILITY_PREFIXES = [
  "bg",
  "text",
  "border",
  "ring",
  "from",
  "to",
  "via",
  "fill",
  "stroke",
  "divide",
  "outline",
  "decoration",
  "placeholder:text",
].join("|");

const FORBIDDEN = [
  { name: "--color-slate", re: /--color-slate\b/g },
  {
    name: "Tailwind default-palette colour utility",
    re: new RegExp(
      `\\b(?:${COLOR_UTILITY_PREFIXES})-(?:${TAILWIND_PALETTE_HUES})-\\d{2,3}\\b`,
      "g"
    ),
  },
  { name: "text-white", re: /\btext-white\b/g },
  { name: "bg-white", re: /\bbg-white\b/g },
  { name: "border-white", re: /\bborder-white(\/\d+)?\b/g },
  { name: "hex colour literal", re: /#[0-9a-fA-F]{6}\b/g },
  // 3-digit shorthand hex (`#fff`, `#c00`) — deliberately NOT matched as a
  // prefix of a 6-digit hex (a negative lookahead rules that out) or as
  // part of a longer hex-like run.
  // Quote-delimited on BOTH sides (the entire string is just the hex code)
  // — unlike the 6-digit rule above, a bare 3-digit run collides with a
  // ticket-number reference in prose ("#123", "#456"...), which is exactly
  // what an unscoped version of this rule matched when it was first
  // added: 90+ findings, all ticket numbers
  // inside test-description strings, zero real hex literals.
  { name: "hex colour literal (3-digit)", re: /(["'`])#[0-9a-fA-F]{3}\1/g },
  // The quote-delimited rule above only catches a 3-digit hex that IS the
  // entire string. Two real shapes slip past it:
  // A hex EMBEDDED in a larger CSS shorthand string
  // (`"1px solid #fff"`) and a Tailwind arbitrary-value bracket
  // (`bg-[#fff]`, `border-[#c00]`). Both are unambiguously colour
  // contexts — a border-style keyword or a `[...]` bracket never
  // precedes a bare issue/PR-number reference the way plain prose does
  // — so neither needs the whole-string anchoring the base rule relies
  // on to dodge "#239"-style false positives.
  {
    name: "hex colour literal (3-digit, CSS shorthand value)",
    re: /\b(?:solid|dashed|dotted|double|groove|ridge|inset|outset)\s+#[0-9a-fA-F]{3}\b/g,
  },
  {
    name: "hex colour literal (3-digit, Tailwind arbitrary value)",
    re: /\[#[0-9a-fA-F]{3}\]/g,
  },
  // Requires an actual argument (a digit or a template `${...}`
  // interpolation) right after the opening paren — `hsl()`/`hsla()`
  // appearing as plain ENGLISH PROSE inside an error-message string (e.g.
  // "not an hsl() string") has nothing between the parens and would
  // otherwise false-positive the same way the unscoped 3-digit-hex rule
  // did.
  { name: "hsl()/hsla() colour literal", re: /\bhsla?\(\s*[\d$]/g },
  // Caught for real by the contrast.spec.ts e2e run:
  // several ternary style values fell back to the bare CSS keyword
  // "white" (e.g. `color: isSelected ? "var(--color-accent-text)" :
  // "white"`) instead of a token — invisible on a light ground exactly
  // like `text-white` was, just not a Tailwind CLASS so the earlier rules
  // above never saw it.
  {
    name: 'CSS colour keyword literal ("white" etc.)',
    re: /:\s*["'](white|black|silver|gray|grey|red|green|blue|yellow|orange)["']/g,
  },
  {
    name: "rgb()/rgba() colour literal",
    re: /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/g,
    // Pure black is the one triple the design treats
    // as decorative/theme-invariant (shadows, scrims) — see this
    // file's own header comment.
    exempt: (m) => m[1] === "0" && m[2] === "0" && m[3] === "0",
  },
];

function relFile(absPath) {
  return path.relative(ADMIN_ROOT, absPath).split(path.sep).join("/");
}

function isAllowlisted(rel, line) {
  for (let i = 0; i < allowlist.length; i++) {
    const entry = allowlist[i];
    if (entry.file !== rel) continue;
    if (entry.contains === "*" || line.includes(entry.contains)) {
      allowlistHits.add(i);
      return true;
    }
  }
  return false;
}

/**
 * Returns the FORBIDDEN rule names matching anywhere in `line` (ignores
 * the allowlist, which is file-scoped rather than a property of a line
 * in isolation). Exported for check-colors.rules.test.ts
 * so the 3-digit-hex/hsl()/Tailwind-palette
 * false-positive gaps this rule set has already caught twice
 * get a real regression test instead of relying on
 * `node check-colors.cjs` staying clean by luck on every future edit.
 */
function findForbiddenInLine(line) {
  const names = [];
  for (const rule of FORBIDDEN) {
    rule.re.lastIndex = 0;
    for (let match = rule.re.exec(line); match !== null; match = rule.re.exec(line)) {
      if (rule.exempt?.(match)) continue;
      names.push(rule.name);
    }
  }
  return names;
}

function main() {
  const files = walk(ADMIN_ROOT, []);

  const findings = [];

  for (const absPath of files) {
    const rel = relFile(absPath);
    const source = fs.readFileSync(absPath, "utf-8");
    const scannable = stripComments(source);
    const lines = scannable.split("\n");

    for (let lineIdx = 0; lineIdx < lines.length; lineIdx++) {
      const line = lines[lineIdx];
      for (const ruleName of findForbiddenInLine(line)) {
        if (isAllowlisted(rel, line)) continue;
        findings.push({
          file: rel,
          line: lineIdx + 1,
          rule: ruleName,
          snippet: line.trim(),
        });
      }
    }
  }

  const staleAllowlistEntries = allowlist
    .map((entry, i) => ({ entry, i }))
    .filter(({ i }) => !allowlistHits.has(i));

  if (findings.length > 0) {
    console.error(`\ncheck-colors: ${findings.length} forbidden colour reference(s) found:\n`);
    for (const f of findings) {
      console.error(`  ${f.file}:${f.line}  [${f.rule}]\n    ${f.snippet}`);
    }
    console.error(
      "\nUse a packages/brand token (var(--color-...) or a color-mix() against one) instead."
    );
    console.error(
      "If this is a genuine exception, add an entry to check-colors.allowlist.json with a reason.\n"
    );
    process.exitCode = 1;
  }

  if (staleAllowlistEntries.length > 0) {
    console.error(
      `\ncheck-colors: ${staleAllowlistEntries.length} stale allowlist entry/entries matched nothing:\n`
    );
    for (const { entry } of staleAllowlistEntries) {
      console.error(`  ${entry.file}  (contains: ${entry.contains})`);
    }
    console.error("\nRemove entries that no longer apply.\n");
    process.exitCode = 1;
  }

  if (findings.length === 0 && staleAllowlistEntries.length === 0) {
    console.log(
      `check-colors: 0 findings (${files.length} files scanned, ${allowlist.length} allowlist entries all in use).`
    );
  }
}

// Guarded so `require("./check-colors.cjs")` from
// check-colors.rules.test.ts doesn't also walk the whole tree and set
// process.exitCode as a side effect of importing it.
if (require.main === module) {
  main();
}

module.exports = { FORBIDDEN, findForbiddenInLine, stripComments };
