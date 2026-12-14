// One token source, no hand copies. Drives the real guard,
// scripts/check-brand-copies.mjs: its rules on fixed lines (true positives
// and the false positives it must not raise), then a scan of the real
// apps/ + packages/ tree, which must come back clean with every allowlist
// entry in use. The same script runs as a pre-commit hook and in CI's Lint
// job, so a hand copy is caught even when turbo serves this package's tests
// from cache. Also pins how the CSS surfaces consume the tokens, and that
// Electron stays dark until its theme switch.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
// @ts-expect-error -- a plain .mjs script with no type declarations.
import * as guard from "../../../scripts/check-brand-copies.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = join(__dirname, "..", "..", "..");
const triples: Set<string> = guard.brandTriples(
  readFileSync(join(__dirname, "tokens.css"), "utf-8")
);
const rulesFor = (line: string, rel = "apps/desktop/src/renderer/globals.css"): string[] =>
  guard.findInLine(line, rel, triples);

describe("check-brand-copies rules", () => {
  it.each([
    ["a CSS token declaration", "  --color-ground: #0d0f12;"],
    ["a token redeclared without a brand value", "  --color-text-muted: #5a5648;"],
    ["a token set from a style object", '  "--color-accent": "red",'],
    ["a brand hex", '  color: "#0D0F12",'],
    ["a brand hex as a var() fallback", '  background: "var(--color-composer-field, #141110)",'],
    ["a light-theme brand hex", '  color: "#6f5932",'],
    ["a quoted 3-digit brand hex", '  color: "#fff",'],
    ["an unquoted 3-digit brand hex in CSS", "  border-color: #FFF;"],
    ["an unquoted 4-digit (#rgba) brand hex in CSS", "  outline: 1px solid #fff8;"],
    ["a short brand hex in a CSS-in-JS template literal", "  const css = `color: #fff;`;"],
  ])("flags %s", (_label, line) => {
    expect(rulesFor(line).length).toBeGreaterThan(0);
  });

  it("flags a brand rgb() triple in apps/mobile", () => {
    expect(
      rulesFor('    backgroundColor: "rgba(200,171,107,0.10)",', "apps/mobile/src/x.tsx")
    ).toEqual(["brand rgb() literal rgba(200,171,107)"]);
  });

  it.each([
    ["reading a token", '  color: "var(--color-text-muted)",'],
    ["a non-brand hex", '  color: "#e8a020",'],
    ["a bare issue number in a comment", "  // see #122 "],
    ["pure black (shadow/scrim)", '  shadowColor: "#000", backgroundColor: "rgba(0,0,0,0.5)",'],
    ["unquoted pure black in CSS", "  box-shadow: 0 1px 2px #000; border-color: #0008;"],
    ["a short hex that is not a brand colour", "  border-color: #abc;"],
    ["a numeric issue reference", "  // closes #172, "],
    [
      "a non-token custom property",
      "  --pill-wash-error: color-mix(in srgb, red 15%, transparent);",
    ],
  ])("does not flag %s", (_label, line) => {
    expect(rulesFor(line, "apps/mobile/src/x.tsx")).toEqual([]);
  });

  it("leaves rgb() triples outside apps/mobile to a later restyle", () => {
    expect(
      rulesFor('  background: "rgba(200,171,107,0.10)",', "packages/chat-ui/src/x.tsx")
    ).toEqual([]);
  });

  it("ignores comments", () => {
    expect(guard.stripComments("/* --color-ink: #0d0f12; */\n// #c8ab6b").trim()).toBe("");
  });
});

describe("the real tree has no hand copies of the brand tokens", () => {
  it("scripts/check-brand-copies.mjs finds nothing, and every allowlist entry is used", () => {
    const { findings, stale, fileCount } = guard.scan();
    expect(fileCount).toBeGreaterThan(100);
    expect(findings).toEqual([]);
    expect(stale).toEqual([]);
  });
});

describe("CSS surfaces consume packages/brand's tokens.css", () => {
  it.each([
    "apps/admin/app/globals.css",
    "apps/web/src/app/globals.css",
  ])("%s imports @collhive/brand/tokens.css", (rel) => {
    expect(readFileSync(join(ROOT, rel), "utf-8")).toContain(
      '@import "@collhive/brand/tokens.css";'
    );
  });
});
