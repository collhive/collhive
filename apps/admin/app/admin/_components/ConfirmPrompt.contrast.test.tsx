/**
 * ConfirmPrompt's Approve/Decline
 * buttons previously used --color-success/--color-text-muted as literal
 * button text on their own wash — but that wash sits on TOP of the
 * prompt's own --color-warm-authority wash (`goldSubtle`), which itself
 * sits on top of the assistant panel's --color-chrome. That two-layer
 * composite measured 3.62-4.19:1 across both themes (below the 4.5
 * floor in every case) — a real regression, not a hypothetical one.
 *
 * **This version reads the REAL rendered `style.color` off the two
 * buttons, not a hand-coded assumption of what colour they use**: an
 * earlier version of
 * this file recomputed the WCAG math from a hard-coded
 * `TEXT_PRIMARY_DARK`/`TEXT_PRIMARY_LIGHT` literal it simply ASSUMED the
 * component used, importing only the wash PERCENTAGE constants
 * (`GOLD_WASH_PCT`/`SUCCESS_WASH_PCT`/`SURFACE_WASH_PCT`) from
 * `ConfirmPrompt.tsx` — never its actual colour choice. That gap was
 * real: during an earlier restyle, a wrong merge
 * resolution of a conflict in `ConfirmPrompt.tsx` would have reverted
 * the Decline button's colour to `--color-text-muted` with NO type
 * error (only the Approve half broke compilation, since `colorSuccess`
 * had been deleted) — and this test, as originally written, would have
 * kept passing regardless, since it never looked at the component at
 * all. Fixed: render the real component, assert the rendered
 * `style.color` string on both buttons FIRST (closing that gap), THEN
 * run the same WCAG relative-luminance/contrast-ratio + alpha-
 * compositing math as before (still hand-copied token literals from
 * `packages/brand/src/tokens.css`, matching `UserAvatar.contrast.test.ts`'s
 * own precedent for the ground-truth RGB values — that part was never
 * the gap; only the disconnect from the component's real output was).
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ConfirmPrompt, GOLD_WASH_PCT, SUCCESS_WASH_PCT, SURFACE_WASH_PCT } from "./ConfirmPrompt";

type Rgb = [number, number, number];

function relativeLuminance([r, g, b]: Rgb): number {
  const srgb = [r, g, b].map((v) => {
    const n = v / 255;
    return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * srgb[0] + 0.7152 * srgb[1] + 0.0722 * srgb[2];
}

function contrastRatio(a: Rgb, b: Rgb): number {
  const l1 = relativeLuminance(a);
  const l2 = relativeLuminance(b);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

/** `color-mix(in srgb, fg pct%, transparent)` painted OVER `base` — a plain linear alpha blend, same model the browser actually paints with. */
function mixOver(base: Rgb, fg: Rgb, pct: number): Rgb {
  const p = pct / 100;
  return [0, 1, 2].map((i) => base[i] * (1 - p) + fg[i] * p) as Rgb;
}

// --color-chrome (packages/brand/src/tokens.css) — the assistant panel's
// own background, the surface ConfirmPrompt's outer div paints its own
// gold wash on top of (AgentPanel.tsx's outer container).
const CHROME_DARK: Rgb = [0x1a, 0x1f, 0x28];
const CHROME_LIGHT: Rgb = [0xeb, 0xe7, 0xde];
// --color-warm-authority — fixed in BOTH themes by design (tokens.css's
// own comment: "deliberately left unchanged").
const WARM_AUTHORITY: Rgb = [0xc8, 0xab, 0x6b];
// --color-success
const SUCCESS_DARK: Rgb = [0x4c, 0xaf, 0x7d];
const SUCCESS_LIGHT: Rgb = [0x27, 0x76, 0x4a];
// --color-text-primary
const TEXT_PRIMARY_DARK: Rgb = [0xff, 0xff, 0xff];
const TEXT_PRIMARY_LIGHT: Rgb = [0x0d, 0x0f, 0x12];

const PENDING = {
  requestId: "req-contrast-1",
  tool: "delete_skill",
  arguments: { skill_id: "abc-123" },
};

describe("ConfirmPrompt Approve/Decline: rendered style.color matches the token this file's math assumes", () => {
  it("both buttons render --color-text-primary as their literal text colour, not --color-success/--color-text-muted", () => {
    render(<ConfirmPrompt pending={PENDING} onApprove={() => {}} onDecline={() => {}} />);
    const approve = screen.getByRole("button", { name: /approve/i });
    const decline = screen.getByRole("button", { name: /decline/i });
    // This assertion is needed because a test
    // that recomputes contrast math without ever reading what colour
    // the component actually renders cannot catch a regression to the
    // WRONG (but still real, still computable) colour.
    expect(approve.style.color).toBe("var(--color-text-primary)");
    expect(decline.style.color).toBe("var(--color-text-primary)");
  });
});

describe("ConfirmPrompt Approve/Decline clear 4.5:1 against the real two-layer wash composite, both themes", () => {
  it.each([
    {
      theme: "dark" as const,
      chrome: CHROME_DARK,
      success: SUCCESS_DARK,
      textPrimary: TEXT_PRIMARY_DARK,
    },
    {
      theme: "light" as const,
      chrome: CHROME_LIGHT,
      success: SUCCESS_LIGHT,
      textPrimary: TEXT_PRIMARY_LIGHT,
    },
  ])("$theme theme", ({ chrome, success, textPrimary }) => {
    // Layer 1: the prompt's own goldSubtle wash over the panel's chrome.
    const goldOverChrome = mixOver(chrome, WARM_AUTHORITY, GOLD_WASH_PCT);

    // Approve: successSubtle wash over layer 1.
    const approveBg = mixOver(goldOverChrome, success, SUCCESS_WASH_PCT);
    const approveRatio = contrastRatio(textPrimary, approveBg);
    expect(approveRatio).toBeGreaterThanOrEqual(4.5);

    // Decline: surfaceSm (a text-primary-tinted wash) over layer 1.
    const declineBg = mixOver(goldOverChrome, textPrimary, SURFACE_WASH_PCT);
    const declineRatio = contrastRatio(textPrimary, declineBg);
    expect(declineRatio).toBeGreaterThanOrEqual(4.5);
  });
});
