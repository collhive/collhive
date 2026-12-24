/** The DOM renderer over the real `@collhive/chat-core` parser. */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { MdDocument } from "@collhive/chat-core";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { MarkdownParser } from "../markdownParser";
import MarkdownBody from "./MarkdownBody";

const chatCss = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "..", "chat-md.css"),
  "utf-8"
);

const TABLE = "| Region | Revenue |\n|:--|--:|\n| EMEA | 120 |\n| APAC | 95 |";

describe("MarkdownBody", () => {
  it("draws headings, paragraphs, emphasis, lists and rules as real elements", () => {
    const { container } = render(
      <MarkdownBody
        text={"# Title\n\nSome **bold**, *em* and ~~gone~~.\n\n- a\n- b\n\n1. one\n2. two\n\n---"}
      />
    );
    expect(screen.getByRole("heading", { level: 2, name: "Title" })).toBeTruthy();
    expect(container.querySelector("strong")?.textContent).toBe("bold");
    expect(container.querySelector("em")?.textContent).toBe("em");
    expect(container.querySelector("del")?.textContent).toBe("gone");
    expect(container.querySelectorAll("ul > li")).toHaveLength(2);
    expect(container.querySelectorAll("ol > li")).toHaveLength(2);
    expect(container.querySelector("hr")).toBeTruthy();
  });

  it("draws a table with th cells scoped to their column", () => {
    const { container } = render(<MarkdownBody text={TABLE} />);
    const heads = [...container.querySelectorAll("th")];
    expect(heads.map((h) => h.textContent)).toEqual(["Region", "Revenue"]);
    expect(heads.every((h) => h.getAttribute("scope") === "col")).toBe(true);
    expect(container.querySelectorAll("tbody tr")).toHaveLength(2);
    expect((container.querySelectorAll("td")[1] as HTMLElement).style.textAlign).toBe("right");
    expect(screen.getByRole("table")).toBeTruthy();
    // No landmark per table: a long answer has many.
    expect(container.querySelector("section, [role=region], [aria-label=Table]")).toBeNull();
  });

  it("scrolls a table inside its own wrapper, never the page", () => {
    const { container } = render(<MarkdownBody text={TABLE} />);
    const wrap = container.querySelector(".chat-md-tablewrap");
    expect(wrap).toBeTruthy();
    expect(wrap?.querySelector("table")).toBeTruthy();
    expect(wrap?.getAttribute("tabindex")).toBe("0");
    expect(wrap?.getAttribute("role")).toBeNull();
    expect(chatCss).toMatch(/\.chat-md-tablewrap\s*\{[^}]*overflow-x:\s*auto/);
    expect(chatCss).toMatch(/\.chat-md-tablewrap\s*\{[^}]*max-width:\s*100%/);
  });

  it("draws a code block with a Copy button for the exact code", () => {
    const { container } = render(<MarkdownBody text={"```py\nprint(1)\n```"} />);
    expect(container.querySelector("pre code")?.textContent).toBe("print(1)");
    expect(screen.getByRole("button", { name: "Copy code" })).toBeTruthy();
  });

  it("draws task-list items as read-only checkboxes", () => {
    const { container } = render(<MarkdownBody text={"- [x] done\n- [ ] todo"} />);
    const boxes = [...container.querySelectorAll<HTMLInputElement>("input[type=checkbox]")];
    expect(boxes.map((b) => b.checked)).toEqual([true, false]);
    expect(boxes.every((b) => b.disabled)).toBe(true);
  });

  it("opens an https link in a new tab with the guarded rel, and shows the real host", () => {
    render(<MarkdownBody text="[Q3 report](https://example.com/q3.pdf)" />);
    const a = screen.getByRole("link", { name: "Q3 report" });
    expect(a.getAttribute("href")).toBe("https://example.com/q3.pdf");
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.getAttribute("rel")).toBe("noopener noreferrer nofollow");
    expect(a.getAttribute("title")).toBe("https://example.com/q3.pdf");
    expect(a.parentElement?.textContent).toBe("Q3 report (example.com)");
  });

  it("shows no host suffix when the text is the address", () => {
    render(<MarkdownBody text="see https://example.com/a" />);
    expect(screen.getByRole("link").parentElement?.textContent).toBe("https://example.com/a");
  });

  it("never makes a javascript: link — it is its plain text", () => {
    const { container } = render(<MarkdownBody text="[click me](javascript:alert(1))" />);
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toBe("click me");
  });

  it("shows raw HTML as literal text and creates no such elements", () => {
    const { container } = render(
      <MarkdownBody text={'<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">'} />
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<script>alert(1)</script>");
    expect(container.textContent).toContain('<img src=x onerror="alert(1)">');
  });

  it("draws an image as its alt text and loads nothing", () => {
    const { container } = render(<MarkdownBody text="![a chart](https://evil.example/x.png)" />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toBe("a chart");
  });

  it("renders half-written input without throwing", () => {
    for (const src of ["```py\nprint(", "| a | b |\n|---|", "**bold", "[x](https://exa"]) {
      const { unmount } = render(<MarkdownBody text={src} />);
      unmount();
    }
  });

  it("draws an answer past the parse cap as plain text", () => {
    const { container } = render(<MarkdownBody text={`# ${"a".repeat(200_001)}`} />);
    expect(container.querySelector("h2")).toBeNull();
    expect(container.textContent?.startsWith("# aaa")).toBe(true);
  });
});

describe("when drawing fails", () => {
  it("shows the raw answer as plain text instead of crashing", async () => {
    const core = await import("@collhive/chat-core");
    const spy = vi.spyOn(core, "parseMarkdown").mockImplementation(() => {
      throw new RangeError("boom");
    });
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      const { container } = render(<MarkdownBody text={"# raw **text**"} />);
      expect(container.textContent).toBe("# raw **text**");
      expect(container.querySelector("h2")).toBeNull();
    } finally {
      spy.mockRestore();
      err.mockRestore();
    }
  });

  it("tries again when the text changes after a failure (the boundary resets)", async () => {
    const core = await import("@collhive/chat-core");
    const real = core.parseMarkdown;
    const spy = vi.spyOn(core, "parseMarkdown").mockImplementation((src, opts) => {
      if (src === "# A") throw new RangeError("boom");
      return real(src, opts);
    });
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      const { container, rerender } = render(<MarkdownBody text="# A" />);
      expect(container.querySelector("h2")).toBeNull();
      expect(container.textContent).toBe("# A");
      rerender(<MarkdownBody text="# B" />);
      expect(container.querySelector("h2")?.textContent).toBe("B");
    } finally {
      spy.mockRestore();
      err.mockRestore();
    }
  });

  it("with no worker registered, a large text no real answer has stays plain (nothing is parsed on the UI thread)", () => {
    const nasty = `${"> ".repeat(20000)}x`;
    const { container } = render(<MarkdownBody text={nasty} />);
    expect(container.textContent).toBe(nasty);
    const stars = "*".repeat(10_000);
    const r2 = render(<MarkdownBody text={stars} />);
    expect(r2.container.textContent).toBe(stars);
  });

  it("a small text no real answer has is refused on the UI thread by the parse itself, and stays plain", () => {
    const nasty = `${"> ".repeat(500)}x`;
    expect(nasty.length).toBeLessThan(2048);
    const { container } = render(<MarkdownBody text={nasty} />);
    expect(container.textContent).toBe(nasty);
    expect(container.querySelector("blockquote")).toBeNull();
    const stars = "*".repeat(1500);
    const r2 = render(<MarkdownBody text={stars} />);
    expect(r2.container.textContent).toBe(stars);
    expect(r2.container.querySelector("em, strong")).toBeNull();
  });
});

describe("styles", () => {
  it("use brand tokens only, for light and dark alike", () => {
    const block = chatCss
      .slice(chatCss.lastIndexOf("/*", chatCss.indexOf("Formatted answers")))
      .replace(/\/\*[\s\S]*?\*\//g, "");
    expect(block).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(block).not.toMatch(/\b(?:rgba?|hsla?)\(/);
    // Colours come from the theme-aware tokens, which re-point under
    // `prefers-color-scheme: light` / `[data-theme]` in @collhive/brand.
    expect(block).toMatch(/var\(--color-border-dark\)/);
    // A link and its host suffix are isolated from the text around them (bidi).
    expect(block).toMatch(/\.chat-md-link\s*\{[^}]*unicode-bidi:\s*isolate/);
    expect(block).toMatch(/\.chat-md-host\s*\{[^}]*unicode-bidi:\s*isolate/);
    expect(block).toMatch(/var\(--color-text-primary\)/);
    expect(block).toMatch(/var\(--color-accent-text\)/);
  });
});

describe("with a worker-style (async) parser", () => {
  const asyncParser = () => {
    let resolveFirst: ((d: MdDocument | null) => void) | null = null;
    const calls: string[] = [];
    const parser: MarkdownParser = {
      parse(text) {
        calls.push(text);
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      },
    };
    return { parser, calls, settle: (d: MdDocument | null) => resolveFirst?.(d) };
  };
  const h = (t: string): MdDocument => ({
    blocks: [{ type: "heading", depth: 2, children: [{ type: "text", value: t }] }],
  });

  it("shows the text plain first, then the formatted result", async () => {
    const { parser, settle } = asyncParser();
    const { container } = render(<MarkdownBody text="## Title" parser={parser} />);
    expect(container.querySelector("h3")).toBeNull();
    expect(container.textContent).toBe("## Title");
    await act(async () => settle(h("Title")));
    expect(container.querySelector("h3")?.textContent).toBe("Title");
  });

  it("keeps the text plain when the parse answers null (too slow or refused)", async () => {
    const { parser, settle } = asyncParser();
    const { container } = render(<MarkdownBody text="## Title" parser={parser} />);
    await act(async () => settle(null));
    expect(container.textContent).toBe("## Title");
    expect(container.querySelector("h3")).toBeNull();
  });

  it("drops an older answer when a newer text has been asked for (latest wins)", async () => {
    const answers: Array<(d: MdDocument | null) => void> = [];
    const parser: MarkdownParser = {
      parse: () => new Promise((resolve) => answers.push(resolve)),
    };
    const { container, rerender } = render(<MarkdownBody text="## One" parser={parser} />);
    rerender(<MarkdownBody text="## Two" parser={parser} />);
    expect(answers).toHaveLength(2);
    await act(async () => answers[1](h("Two")));
    await act(async () => answers[0](h("One"))); // the stale one arrives late
    expect(container.querySelector("h3")?.textContent).toBe("Two");
  });
});

describe("a streamed answer crossing the UI-thread limit", () => {
  const h = (t: string): MdDocument => ({
    blocks: [{ type: "heading", depth: 2, children: [{ type: "text", value: t }] }],
  });
  it("stays formatted while the worker parse is pending, then takes the new result", async () => {
    let settle: ((d: MdDocument | null) => void) | null = null;
    const cancelled: string[] = [];
    const parser: MarkdownParser = {
      // Small texts are decided at once; the big one has to go to the worker.
      parseSync: (text) => (text.length < 50 ? h("small") : undefined),
      parse: () =>
        new Promise((resolve) => {
          settle = resolve;
        }),
      cancel: (key) => cancelled.push(key),
    };
    const { container, rerender } = render(<MarkdownBody text="## small" parser={parser} />);
    expect(container.querySelector("h3")?.textContent).toBe("small");
    rerender(<MarkdownBody text={`## big ${"x".repeat(80)}`} parser={parser} />);
    // Pending: still the formatted heading, not the raw text.
    expect(container.querySelector("h3")?.textContent).toBe("small");
    expect(container.textContent).not.toContain("##");
    await act(async () => settle?.(h("big")));
    expect(container.querySelector("h3")?.textContent).toBe("big");
    // An explicit null from the worker is plain text.
    rerender(<MarkdownBody text={`## bigger ${"x".repeat(90)}`} parser={parser} />);
    await act(async () => settle?.(null));
    expect(container.querySelector("h3")).toBeNull();
    expect(container.textContent).toContain("## bigger");
  });

  it("cancels its queued request when the bubble goes away", () => {
    const cancelled: string[] = [];
    const parser: MarkdownParser = {
      parse: () => new Promise(() => {}),
      cancel: (key) => cancelled.push(key),
    };
    const { unmount } = render(<MarkdownBody text="## x" parser={parser} />);
    unmount();
    expect(cancelled).toHaveLength(1);
  });
});
