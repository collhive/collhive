/**
 * The sidebar dot of a conversation row: one dot per
 * state, each with its accessible label, none without an activity. Colours and
 * the pulse are chat.css (tokens only; static under prefers-reduced-motion).
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { makeConversation } from "../testing/conversationGroups";
import ConversationListItem from "./ConversationListItem";

function renderRow(activity?: Parameters<typeof makeConversation>[0]["activity"]) {
  return render(
    <ConversationListItem
      conversation={makeConversation({ id: "c1", title: "Billing", activity })}
      selected={false}
      onSelect={vi.fn()}
      onRequestDelete={vi.fn()}
      onTogglePin={vi.fn()}
      onRename={vi.fn().mockResolvedValue(undefined)}
    />
  );
}

describe("ConversationListItem — the activity dot", () => {
  it.each([
    ["busy", "Working"],
    ["needs_input", "Needs your input"],
    ["ready", "Results ready"],
    ["failed", "Failed"],
    ["stopped", "Stopped"],
  ] as const)("%s shows a dot labelled %s", (activity, label) => {
    renderRow(activity);
    const dot = screen.getByRole("img", { name: label });
    expect(dot.getAttribute("data-activity")).toBe(activity);
    expect(screen.getAllByRole("img", { name: /.+/ })).toHaveLength(1);
  });

  it("shows no dot without an activity", () => {
    renderRow(null);
    expect(screen.queryByRole("img", { name: /Working|Needs|ready|Failed|Stopped/ })).toBeNull();
    expect(document.querySelector(".chat-activity-dot")).toBeNull();
  });
});

describe("chat.css — the dot colours", () => {
  const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../chat.css"), "utf-8");

  it.each([
    ["busy", "--color-accent-text"],
    ["needs_input", "--color-attention"],
    ["ready", "--color-success"],
    ["failed", "--color-error"],
    ["stopped", "--color-text-muted"],
  ])("%s uses %s", (activity, token) => {
    const rule = css.match(
      new RegExp(`\\.chat-activity-dot\\[data-activity="${activity}"\\]\\s*\\{([^}]*)\\}`)
    );
    expect(rule?.[1]).toContain(`var(${token})`);
  });

  it("pulses only the busy dot, and not under prefers-reduced-motion", () => {
    expect(css).toMatch(
      /\.chat-activity-dot\[data-activity="busy"\]\s*\{[^}]*animation:\s*chat-activity-pulse/
    );
    expect(css).toMatch(
      /@media \(prefers-reduced-motion: reduce\)\s*\{\s*\.chat-activity-dot\[data-activity="busy"\]\s*\{\s*animation:\s*none/
    );
  });
});

describe("the dot colours hold in both themes (WCAG 1.4.11)", () => {
  const tokens = readFileSync(
    join(dirname(fileURLToPath(import.meta.url)), "../../../brand/src/tokens.css"),
    "utf-8"
  );
  const block = (open: string) =>
    tokens.slice(tokens.indexOf(open), tokens.indexOf("}", tokens.indexOf(open)));
  const dark = block(":root {");
  const light = block(':root[data-theme="light"] {');
  const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../chat.css"), "utf-8");

  function value(theme: string, token: string): string {
    const pick = (b: string) => b.match(new RegExp(`${token}:\\s*(#[0-9a-fA-F]{6})`))?.[1];
    const v = (theme === "light" ? pick(light) : undefined) ?? pick(dark);
    if (!v) throw new Error(`no value for ${token}`);
    return v;
  }
  function luminance(hex: string): number {
    const [r, g, b] = [1, 3, 5].map((i) => {
      const c = Number.parseInt(hex.slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  function contrast(a: string, b: string): number {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
  }

  it.each([
    "busy",
    "needs_input",
    "ready",
    "failed",
    "stopped",
  ])("%s is at least 3:1 against the sidebar fill (--color-chrome) in light and dark", (activity) => {
    const token = css.match(
      new RegExp(`\\[data-activity="${activity}"\\]\\s*\\{[^}]*?var\\((--color-[\\w-]+)\\)`)
    )?.[1];
    expect(token).toBeTruthy();
    for (const theme of ["dark", "light"]) {
      const ratio = contrast(value(theme, token as string), value(theme, "--color-chrome"));
      expect(ratio, `${activity} (${token}) on ${theme}`).toBeGreaterThanOrEqual(3);
    }
  });
});
