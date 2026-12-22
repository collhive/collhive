import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const dir = dirname(fileURLToPath(import.meta.url));
const strip = (text: string) => text.replace(/\/\*[\s\S]*?\*\//g, "");
const chatCss = readFileSync(join(dir, "chat.css"), "utf-8");
const bubblesCss = readFileSync(join(dir, "chat-bubbles.css"), "utf-8");
// The bubble rules live in chat-bubbles.css (chat.css imports it), so the
// colour and opacity checks read both files.
const code = strip(chatCss) + strip(bubblesCss);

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

  it("keeps the bubble rules in chat-bubbles.css, imported by chat.css and the admin portal", () => {
    const bubbles = strip(bubblesCss);
    expect(bubbles).toMatch(/\.chat-ububble::before/);
    expect(bubbles).toMatch(/\.chat-abubble\.chat-tail::after/);
    expect(strip(chatCss)).not.toMatch(/\.chat-[ua]bubble/);
    expect(strip(chatCss)).toMatch(/@import "\.\/chat-bubbles\.css";/);
    const admin = readFileSync(join(dir, "../../../apps/admin/app/globals.css"), "utf-8");
    expect(admin).toMatch(/@import "@collhive\/chat-ui\/src\/chat-bubbles\.css";/);
  });
});
