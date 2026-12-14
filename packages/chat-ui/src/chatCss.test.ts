import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "chat.css"), "utf-8");
const code = css.replace(/\/\*[\s\S]*?\*\//g, "");

// chat.css holds the few rules inline styles cannot express (bubble tails,
// focus ring, placeholder). tokens only, no raw colours.
describe("chat.css", () => {
  it("has no hex colours and no rgb()/hsl() literal besides the decorative black shadow", () => {
    expect(code).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    const literals = code.match(/\b(?:rgba?|hsla?)\([^)]*\)/g) ?? [];
    expect(literals).toEqual([]);
  });

  it("declares no brand colour token of its own", () => {
    expect(code).not.toMatch(/--color-[\w-]+\s*:/);
  });

  it("keeps the bubble tails opaque over the thread ground", () => {
    // The tail's fill reaches over the bubble's own border row, so it must
    // not be a translucent wash over transparent.
    expect(code).toMatch(/\.chat-ububble\s*\{[^}]*color-mix\([^;]*var\(--color-ink\)\)/);
    expect(code).toMatch(/\.chat-abubble\s*\{[^}]*color-mix\([^;]*var\(--color-ink\)\)/);
  });
});
