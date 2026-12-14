#!/usr/bin/env node
/**
 * Sharp-corners guard rail ("epic acceptance: sharp corners /
 * 'every page on the primitives' is not met").
 *
 * The admin design is unambiguous: `border-radius: 0`
 * on `.btn`, `.field input/select/textarea`, `.card`, `.metric`, `.pill`,
 * `.tablewrap`, `.kebabmenu`, `.segmented` — even `.avatar` and `.dot`.
 * The primitives themselves (`Btn`/`Pill`/`Card`/`DataTable`/`Input`/...)
 * were already `rounded-none`; this lint exists because 139
 * `rounded-{sm,md,lg,xl,2xl,3xl}` occurrences across 54 page-level files
 * (hand-rolled tab strips, selects, textareas, buttons — reaching for a
 * Tailwind rounding utility instead of the shared primitive) survived
 * the design's own "every page migrated" claim, plus 33 `rounded-full`
 * occurrences of which most were badges/pills that should be square too.
 *
 * Mirrors `check-colors.cjs`'s exact shape (line-scan + file-scoped
 * allowlist with a `reason`, same SKIP_DIRS, same stale-entry check) —
 * a regex-per-line check is sufficient here (unlike
 * `check-no-dialog-inputs.cjs`'s AST walk): "does this line contain a
 * rounding utility" needs no nesting/subtree reasoning.
 *
 * Forbidden: any `rounded-{sm,md,lg,xl,2xl,3xl}` Tailwind utility
 * (unconditionally — the design draws NO sharp-cornered element at any of
 * these sizes) and `rounded-full` (usually a badge/pill/chip that should
 * be `rounded-none` like `.pill`/`.delta` — but see the allowlist for the
 * real, deliberate exceptions this app draws as round:
 * toggle-switch tracks/knobs, a radio-button's circular indicator, a
 * small colour-coded status dot, and a persona/user identicon avatar —
 * `apps/admin/app/admin/_components/AdminShell.tsx`'s own sidebar
 * identity chip is the design's `.avatar`, already `rounded-none`; the
 * ROUND identicon avatars are a DIFFERENT element
 * (see `PersonaAvatar.tsx`'s own header comment), not the design's
 * shared `.avatar`). `rounded-none`
 * itself and directional variants (`rounded-t-*`, etc. — none exist in
 * this tree today) are never flagged.
 *
 * `check-radius.allowlist.json` (same directory, same `{file, contains,
 * reason}` shape as `check-colors.allowlist.json`) lists the genuine
 * `rounded-full` exceptions above. An allowlist entry matching no
 * finding is stale and fails the run, same as check-colors.cjs.
 *
 * Scope: `apps/admin`, same tree check-colors.cjs walks (node_modules/
 * .next/.turbo/test-results/e2e/scripts skipped) — `.ts`/`.tsx` (widened
 * from `.tsx`-only,
 * so the `borderRadius:` rule reaches shared `.ts` style-object modules
 * too, e.g. `fieldControlStyle.ts`); still no `.css`/`.cjs` — Tailwind
 * class strings live in JSX `className`, not those.
 *
 * Usage: `node apps/admin/scripts/check-radius.cjs` (wired as
 * `npm run lint:radius` in apps/admin/package.json).
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");

const ADMIN_ROOT = path.resolve(__dirname, "..");
const ALLOWLIST_PATH = path.join(__dirname, "check-radius.allowlist.json");
// Widened to include `.ts` — the new `borderRadius:` rule needs to reach shared
// style-object files too, e.g. `fieldControlStyle.ts` (a `.ts` module
// consumed by several `.tsx` components), not just JSX-bearing `.tsx`.
const SCAN_EXTENSIONS = [".ts", ".tsx"];

const SKIP_DIRS = new Set(["node_modules", ".next", ".turbo", "test-results", "e2e", "scripts"]);

/** Strips `/* *\/` block comments and whole-line `//` comments, preserving
 * line numbers (blanks matched spans rather than removing them) — same
 * approach and same reason as check-colors.cjs's own stripComments:
 * documentation that MENTIONS a rounding utility in prose (e.g. a test's
 * "the count badge is a <span> with rounded-full styling" comment)
 * shouldn't itself read as a violation. */
function stripComments(source) {
  let out = source.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "));
  out = out
    .split("\n")
    .map((line) => (line.trimStart().startsWith("//") ? "" : line))
    .join("\n");
  return out;
}

/** @type {{file: string, contains: string, reason: string}[]} */
const allowlist = JSON.parse(fs.readFileSync(ALLOWLIST_PATH, "utf-8"));
const allowlistHits = new Set();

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

const FORBIDDEN = [
  {
    // Widened to
    // also catch the SUFFIX-LESS `rounded` utility (Tailwind's own
    // default, 4px) — the original sweep/lint only matched
    // `rounded-{sm,md,lg,xl,2xl,3xl}` and missed every bare `rounded`
    // outright (57 occurrences across 27 files survived). The optional
    // group + `(?!-)` means this still does NOT match `rounded-none`
    // (correct, sharp) or `rounded-full` (its own rule below, separately
    // allowlisted).
    name: "rounded / rounded-{sm,md,lg,xl,2xl,3xl} utility",
    re: /\brounded(-(sm|md|lg|xl|2xl|3xl))?\b(?!-)/g,
  },
  { name: "rounded-full utility", re: /\brounded-full\b/g },
  // An inline
  // `style={{ borderRadius: ... }}` bypasses the Tailwind-class rules
  // above entirely (Combobox.tsx set `borderRadius: "0.5rem"` this way).
  // Value-blind by design (mirrors check-colors.cjs's own `"*"`
  // allowlist shape) — a literal `borderRadius: 0` is exactly as
  // correct as `rounded-none`, but distinguishing "the value is `0`"
  // from "the value is `0.5rem`" in a single-line regex is more
  // fragile than just allowlisting the (rare) already-correct sites
  // with a reason.
  { name: "inline borderRadius style", re: /\bborderRadius\s*:/g },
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

/** Exported for check-radius.rules.test.ts, same reason
 * check-colors.cjs exports findForbiddenInLine. */
function findForbiddenInLine(line) {
  const names = [];
  for (const rule of FORBIDDEN) {
    rule.re.lastIndex = 0;
    for (let match = rule.re.exec(line); match !== null; match = rule.re.exec(line)) {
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
    const lines = stripComments(source).split("\n");

    for (let lineIdx = 0; lineIdx < lines.length; lineIdx++) {
      const line = lines[lineIdx];
      for (const ruleName of findForbiddenInLine(line)) {
        if (isAllowlisted(rel, line)) continue;
        findings.push({ file: rel, line: lineIdx + 1, rule: ruleName, snippet: line.trim() });
      }
    }
  }

  const staleAllowlistEntries = allowlist
    .map((entry, i) => ({ entry, i }))
    .filter(({ i }) => !allowlistHits.has(i));

  if (findings.length > 0) {
    console.error(`\ncheck-radius: ${findings.length} rounded-corner utility/utilities found:\n`);
    for (const f of findings) {
      console.error(`  ${f.file}:${f.line}  [${f.rule}]\n    ${f.snippet}`);
    }
    console.error(
      "\nThe admin design draws sharp corners everywhere " +
        "— use rounded-none, or a shared primitive that already is (Btn/Pill/Card/" +
        "Input/Select/Textarea/DataTable/...)."
    );
    console.error(
      "If this is a genuine exception (a toggle switch, a radio indicator, a status " +
        "dot, an identicon avatar), add an entry to check-radius.allowlist.json with a reason.\n"
    );
    process.exitCode = 1;
  }

  if (staleAllowlistEntries.length > 0) {
    console.error(
      `\ncheck-radius: ${staleAllowlistEntries.length} stale allowlist entry/entries matched nothing:\n`
    );
    for (const { entry } of staleAllowlistEntries) {
      console.error(`  ${entry.file}  (contains: ${entry.contains})`);
    }
    console.error("\nRemove entries that no longer apply.\n");
    process.exitCode = 1;
  }

  if (findings.length === 0 && staleAllowlistEntries.length === 0) {
    console.log(
      `check-radius: 0 findings (${files.length} files scanned, ${allowlist.length} allowlist entries all in use).`
    );
  }
}

if (require.main === module) {
  main();
}

module.exports = { FORBIDDEN, findForbiddenInLine };
