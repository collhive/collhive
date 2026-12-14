import { describe, expect, it, vi } from "vitest";
import type { MdBlock, MdInline } from "./markdown";
import {
  BLOCK_DELIMITER_LIMIT,
  DELIMITER_RUN_LIMIT,
  hostOf,
  isPathologicalMarkdown,
  MAX_MARKDOWN_CHARS,
  needsWholeParse,
  parseMarkdown,
  parseMarkdownWhole,
  plainText,
  safeHref,
} from "./markdown";

function blocksOf(src: string): MdBlock[] {
  const doc = parseMarkdown(src);
  if (!doc) throw new Error("not parsed");
  return doc.blocks;
}
function firstInlines(src: string): MdInline[] {
  const b = blocksOf(src)[0];
  if (b.type !== "paragraph" && b.type !== "heading") throw new Error(`got ${b.type}`);
  return b.children;
}
/** Every node type present anywhere in a tree (to assert what can never appear). */
function typesIn(value: unknown, acc = new Set<string>()): Set<string> {
  if (Array.isArray(value)) for (const v of value) typesIn(v, acc);
  else if (value && typeof value === "object") {
    const o = value as Record<string, unknown>;
    if (typeof o.type === "string") acc.add(o.type);
    for (const v of Object.values(o)) typesIn(v, acc);
  }
  return acc;
}
function links(src: string) {
  return [...typesIn(blocksOf(src))].includes("link")
    ? JSON.stringify(blocksOf(src)).match(/"type":"link"[^}]*/g)
    : null;
}

describe("allowed elements", () => {
  it("headings 1-4, deeper ones drawn as 4", () => {
    const b = blocksOf("# a\n\n## b\n\n### c\n\n#### d\n\n##### e\n\n###### f");
    expect(b.map((x) => (x.type === "heading" ? x.depth : 0))).toEqual([1, 2, 3, 4, 4, 4]);
  });

  it("paragraph, strong, emphasis, strikethrough, inline code, break", () => {
    const i = firstInlines("a **b** *c* ~~d~~ `e`  \nf");
    expect(i.map((n) => n.type)).toEqual([
      "text",
      "strong",
      "text",
      "emphasis",
      "text",
      "delete",
      "text",
      "inlineCode",
      "break",
      "text",
    ]);
  });

  it("nested ordered and unordered lists keep start and nesting", () => {
    const [l] = blocksOf("3. one\n   - sub\n4. two");
    expect(l).toMatchObject({ type: "list", ordered: true, start: 3 });
    if (l.type !== "list") throw new Error();
    expect(l.items).toHaveLength(2);
    expect(l.items[0].children.map((c) => c.type)).toEqual(["paragraph", "list"]);
  });

  it("task list items carry checked state, plain items null", () => {
    const [l] = blocksOf("- [x] done\n- [ ] todo\n- plain");
    if (l.type !== "list") throw new Error();
    expect(l.items.map((i) => i.checked)).toEqual([true, false, null]);
  });

  it("GFM table with alignment, header and rows", () => {
    const [t] = blocksOf("| a | b |\n|:--|--:|\n| 1 | **2** |\n| 3 | 4 |");
    if (t.type !== "table") throw new Error();
    expect(t.align).toEqual(["left", "right"]);
    expect(t.head.map(plainText)).toEqual(["a", "b"]);
    expect(t.rows).toHaveLength(2);
    expect(t.rows[0][1][0].type).toBe("strong");
  });

  it("fenced code keeps lang and exact value; indented code too", () => {
    const [c, d] = blocksOf("```ts\nconst a = 1;\n  b\n```\n\n    indented");
    expect(c).toEqual({ type: "code", lang: "ts", value: "const a = 1;\n  b" });
    expect(d).toMatchObject({ type: "code", lang: null, value: "indented" });
  });

  it("blockquote and thematic break", () => {
    const b = blocksOf("> quoted\n\n---\n\nafter");
    expect(b.map((x) => x.type)).toEqual(["blockquote", "thematicBreak", "paragraph"]);
  });
});

describe("raw HTML stays literal", () => {
  it.each([
    "<script>alert(1)</script>",
    '<img src=x onerror="alert(1)">',
    '<a href="https://evil.example">x</a>',
    "<iframe src=x></iframe>",
  ])("block-level %s is text", (html) => {
    const b = blocksOf(html);
    expect(b).toHaveLength(1);
    expect(b[0]).toMatchObject({ type: "paragraph" });
    expect(plainText((b[0] as { children: MdInline[] }).children)).toBe(html);
    expect(typesIn(b).has("link")).toBe(false);
  });

  it("inline HTML inside a sentence is text", () => {
    const i = firstInlines('hi <img src=x onerror="a()"> and <b>bold</b>');
    expect(plainText(i)).toBe('hi <img src=x onerror="a()"> and <b>bold</b>');
    expect(i.every((n) => n.type === "text")).toBe(true);
  });
});

describe("images never load", () => {
  it("render as their alt text", () => {
    expect(plainText(firstInlines("![a chart](https://evil.example/x.png?d=secret)"))).toBe(
      "a chart"
    );
  });
  it("render the bare URL as text when there is no alt", () => {
    const i = firstInlines("![](https://evil.example/x.png)");
    expect(i).toEqual([{ type: "text", value: "https://evil.example/x.png" }]);
  });
  it("a reference-style image is alt text too", () => {
    const b = blocksOf("![logo][l]\n\n[l]: https://evil.example/l.png");
    expect(b).toHaveLength(1);
    expect(plainText((b[0] as { children: MdInline[] }).children)).toBe("logo");
  });
  it("an image inside a link keeps no image and no unsafe href", () => {
    const i = firstInlines("[![alt](https://e.example/i.png)](https://ok.example)");
    expect(typesIn(i).has("image")).toBe(false);
  });
});

describe("link schemes", () => {
  const plain = (src: string, text: string) => {
    const i = firstInlines(src);
    expect(typesIn(i).has("link")).toBe(false);
    expect(plainText(i)).toBe(text);
  };
  it("javascript: is plain text", () => plain("[x](javascript:alert(1))", "x"));
  it("JaVaScRiPt: is plain text", () => plain("[x](JaVaScRiPt:alert(1))", "x"));
  it("an entity-encoded javascript: is plain text", () =>
    plain("[x](&#106;avascript:alert(1))", "x"));
  it("a hex-entity javascript: is plain text", () => plain("[x](&#x6A;avascript:alert(1))", "x"));
  it("a leading-space javascript: in angle brackets is plain text", () =>
    plain("[x](< javascript:alert(1)>)", "x"));
  it("a tab inside the scheme is plain text", () => plain("[x](<java\tscript:alert(1)>)", "x"));
  it("data: is plain text", () => plain("[x](data:text/html,<b>hi</b>)", "x"));
  it("file: is plain text", () => plain("[x](file:///etc/passwd)", "x"));
  it("vbscript: is plain text", () => plain("[x](vbscript:msgbox(1))", "x"));
  it("an app-internal scheme is plain text", () => plain("[x](collhive://settings)", "x"));
  it("a relative URL is plain text", () => plain("[x](/admin/users)", "x"));
  it("a bare relative path is plain text", () => plain("[x](page.html)", "x"));
  it("a protocol-relative URL is plain text", () => plain("[x](//evil.example/a)", "x"));
  it("an authority-less https: is plain text", () => plain("[x](https:evil)", "x"));
  it("an autolink with a bad scheme is plain text", () =>
    plain("<javascript:alert(1)>", "javascript:alert(1)"));
  it("a reference link to javascript: is plain text", () =>
    plain("[x][r]\n\n[r]: javascript:alert(1)", "x"));

  it("https, http and mailto become links", () => {
    expect(firstInlines("[a](https://example.com/p?q=1)")[0]).toMatchObject({
      type: "link",
      href: "https://example.com/p?q=1",
    });
    expect(firstInlines("[a](http://example.com)")[0]).toMatchObject({ type: "link" });
    expect(firstInlines("[mail](mailto:a@example.com)")[0]).toMatchObject({
      type: "link",
      href: "mailto:a@example.com",
      host: "a@example.com",
    });
  });
  it("an uppercase HTTPS scheme is a link", () => {
    expect(firstInlines("[a](HTTPS://example.com)")[0]).toMatchObject({ type: "link" });
  });
  it("a reference link to https resolves", () => {
    expect(firstInlines("[a][r]\n\n[r]: https://example.com")[0]).toMatchObject({
      type: "link",
      href: "https://example.com",
    });
  });
  it("an undefined reference stays as text", () => {
    expect(typesIn(firstInlines("[a][nope]")).has("link")).toBe(false);
  });
  it("bare URLs and www. are autolinked, as themselves (no host suffix)", () => {
    const i = firstInlines("see https://example.com/a and www.example.org");
    const l = i.filter((n) => n.type === "link");
    expect(l).toHaveLength(2);
    expect(l.every((n) => n.type === "link" && n.host === null)).toBe(true);
  });
  it("autolinks cannot smuggle a bad scheme", () => {
    expect(links("see <data:text/html;base64,AAAA>")).toBeNull();
  });
});

describe("host suffix", () => {
  it("is the host when the text differs from the address", () => {
    expect(firstInlines("[Q3 report](https://example.com/q3.pdf)")[0]).toMatchObject({
      host: "example.com",
    });
  });
  it("shows the real host of a disguised link", () => {
    expect(firstInlines("[https://good.example](https://evil.example/x)")[0]).toMatchObject({
      host: "evil.example",
    });
  });
  it("refuses an address with user info: plain text, never a link", () => {
    for (const src of [
      "[x](https://good.example@evil.example/)",
      "[https://good.example@evil.example/](https://good.example@evil.example/)",
      "[x](https://user:pw@evil.example/)",
    ]) {
      expect(typesIn(firstInlines(src)).has("link")).toBe(false);
    }
    expect(safeHref("https://a@b.example/")).toBeNull();
  });
  it("keeps the port", () => {
    expect(firstInlines("[x](http://example.com:8080/a)")[0]).toMatchObject({
      host: "example.com:8080",
    });
  });
  it("is null when the text is the address itself", () => {
    expect(firstInlines("[https://example.com/a](https://example.com/a)")[0]).toMatchObject({
      host: null,
    });
    expect(firstInlines("[example.com/a](https://example.com/a)")[0]).toMatchObject({
      host: null,
    });
  });
  it("shows a look-alike Unicode domain in its punycode form, even when the text is the address", () => {
    // Cyrillic а (U+0430), not a Latin a.
    const l = firstInlines("[https://аpple.com](https://аpple.com)")[0];
    expect(l).toMatchObject({ type: "link", host: "xn--pple-43d.com" });
    const m = firstInlines("[click](https://аpple.com/x)")[0];
    expect(m).toMatchObject({ host: "xn--pple-43d.com" });
  });
  it("refuses bidi and zero-width format characters in an address", () => {
    for (const bad of ["\u202e", "\u200b", "\u2066", "\u200d", "\ufeff"]) {
      expect(safeHref(`https://exa${bad}mple.com/`)).toBeNull();
      expect(typesIn(firstInlines(`[x](<https://exa${bad}mple.com/>)`)).has("link")).toBe(false);
    }
  });
});

describe("helpers", () => {
  it("safeHref passes only the three schemes, trimmed", () => {
    expect(safeHref("  https://a.example ")).toBe("https://a.example");
    expect(safeHref("javascript:1")).toBeNull();
    expect(safeHref("")).toBeNull();
    expect(safeHref("https://")).toBeNull();
    expect(safeHref("mailto:")).toBeNull();
    expect(safeHref("https://a.example/ b")).toBeNull();
    expect(safeHref("https://a.example/\u0085")).toBeNull();
  });
  it("hostOf", () => {
    expect(hostOf("https://User:pw@Example.com:81/p")).toBe("example.com:81");
    expect(hostOf("mailto:Bob@Example.com?subject=x")).toBe("bob@example.com");
  });
});

describe("half-written streaming input never throws", () => {
  const cases: [string, string][] = [
    ["unclosed fence", "text\n\n```python\nprint(1)\nmore"],
    ["fence opener only", "```"],
    ["table header only", "| a | b |"],
    ["table with delimiter, no rows", "| a | b |\n|---|---|"],
    ["table cut mid-row", "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 |"],
    ["unclosed bold", "this is **bold"],
    ["unclosed emphasis", "this is *em"],
    ["unclosed code span", "use `code"],
    ["unclosed link text", "[label"],
    ["link without close", "[label](https://exa"],
    ["unclosed link destination", "[a](<https://x"],
    ["lone image", "![alt"],
    ["unclosed html", "<div"],
    ["empty", ""],
    ["only whitespace", "  \n\n \t"],
    ["lone marker", "#"],
    ["trailing backslash", "a \\"],
  ];
  it.each(cases)("%s", (_n, src) => {
    expect(() => parseMarkdown(src)).not.toThrow();
  });

  it("every prefix of a realistic answer parses", () => {
    const answer =
      "# Report\n\nSome **bold** and a [link](https://example.com).\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n- [x] a\n- b\n\n```js\nlet a = 1;\n```\n\n> quote\n\n1. one\n2. two\n";
    for (let n = 0; n <= answer.length; n++) {
      const doc = parseMarkdown(answer.slice(0, n));
      expect(doc).not.toBeNull();
    }
  });
});

describe("limits", () => {
  it("returns null past MAX_MARKDOWN_CHARS", () => {
    expect(parseMarkdown("a".repeat(MAX_MARKDOWN_CHARS + 1))).toBeNull();
    expect(parseMarkdown("a".repeat(100))).not.toBeNull();
  });
  it("deeply nested quotes and lists flatten instead of overflowing", () => {
    expect(() => parseMarkdown(`${"> ".repeat(50)}deep`)).not.toThrow();
    const doc = parseMarkdown(`${"> ".repeat(50)}deep`);
    expect(JSON.stringify(doc).length).toBeLessThan(20_000);
    expect(JSON.stringify(doc)).toContain("deep");
  });
  it("deeply nested emphasis does not blow the stack", () => {
    expect(() => parseMarkdown(`${"*a ".repeat(200)}x${" a*".repeat(200)}`)).not.toThrow();
  });
});

describe("the tree holds only allow-listed node types", () => {
  it("whatever the input", () => {
    const doc = parseMarkdown(
      "# h\n\n<b>x</b> ![i](https://e.example/a.png) [l](javascript:1) [^1]\n\n[^1]: foot\n\n---\n\n| a |\n|---|\n| b |\n\n- [ ] t\n\n```\nc\n```\n\n> q\n\n[r]: https://e.example"
    );
    const allowed = new Set([
      "paragraph",
      "heading",
      "list",
      "blockquote",
      "code",
      "thematicBreak",
      "table",
      "text",
      "strong",
      "emphasis",
      "delete",
      "inlineCode",
      "break",
      "link",
    ]);
    const found = typesIn(doc?.blocks);
    // The tree's own bookkeeping keys ("items", "head"...) hold no `type`.
    for (const t of found) expect(allowed.has(t)).toBe(true);
    expect(found.has("html")).toBe(false);
    expect(found.has("image")).toBe(false);
  });
});

describe("segmented parsing equals parsing the document whole", () => {
  const corpus = [
    "# T\n\npara one\nsecond line\n\n## U\n\n- a\n- b\n\n  more of b\n- c\n\nafter list\n\n> q\n\n> q2",
    "1. one\n\n2. two\n\n3. three\n\nend",
    "- a\n\n- b\n\ntext\n\n* x\n\n* y",
    "| a | b |\n|---|---|\n| 1 | 2 |\n\n| c |\n|---|\n| 3 |\n\ntext",
    "```py\nx = 1\n\n# not a heading\n\ny = 2\n```\n\nafter\n\n~~~\n\nraw\n\n~~~\n\ndone",
    "```\nunclosed\n\n# still code\n\ntext",
    "[a][r] and [b]\n\n[r]: https://example.com\n\nmore",
    "<div>\nhtml\n</div>\n\n<pre>\n\nkept\n\n</pre>\n\ntail",
    "para\n\n    indented code\n\n    more\n\npara",
    "text\n\n---\n\n***\n\n# h\n\n2024 was a year\n\n- [x] t\n\n- [ ] u",
    "a\r\n\r\nb\r\n\r\n# c\r\n",
    "> quote\n>\n> more\n\ntext\n\n    - not a list",
  ];
  const strip = (d: ReturnType<typeof parseMarkdown>) => JSON.stringify(d);
  it.each(corpus.map((c, i) => [i, c] as const))("corpus %i, and every prefix of it", (_i, src) => {
    for (let n = 0; n <= src.length; n++) {
      const part = src.slice(0, n);
      expect(strip(parseMarkdown(part))).toBe(strip(parseMarkdownWhole(part)));
    }
  });

  it("returns the same block objects for an unchanged segment", () => {
    const a = parseMarkdown("# One\n\npara\n\n## Two\n\nstreaming");
    const b = parseMarkdown("# One\n\npara\n\n## Two\n\nstreaming more");
    expect(a?.blocks[0]).toBe(b?.blocks[0]);
    expect(a?.blocks[1]).toBe(b?.blocks[1]);
    expect(a?.blocks[3]).not.toBe(b?.blocks[3]);
  });
});

describe("needsWholeParse", () => {
  it("flags what the cut rule does not model", () => {
    for (const src of [
      "[a]: https://x.example",
      "> [a]: https://x.example",
      "- [^1]: note",
      "<div>x",
      "<!-- c",
      "  ```\ncode\n  ```",
      "- ```\ncode",
    ]) {
      expect(needsWholeParse(src)).toBe(true);
    }
    expect(needsWholeParse("# h\n\ntext [x] more\n\n```js\nlet a;\n```\n\n- a")).toBe(false);
  });
});

describe("never throws, whatever the nesting or the delimiters", () => {
  const nasty: [string, string][] = [
    ["alternating *a x 20000", "*a".repeat(20000)],
    ["*a x 4000 + b + c* x 4000", `${"*a ".repeat(4000)}b${" c*".repeat(4000)}`],
    ["~a x 10000", "~a".repeat(10000)],
    ["5000 bare '>'", `${">".repeat(5000)}x`],
    ["'>1. ' x 2000", ">1. ".repeat(2000)],
    ["20000 nested quotes", `${"> ".repeat(20000)}x`],
    ["5000 nested quotes", `${"> ".repeat(5000)}x`],
    ["deep list nesting", `${"- ".repeat(5000)}x`],
    ["mixed quote and list nesting", `${"> - ".repeat(3000)}x`],
    ["quote/list/ordered mix", `${"> 1. ".repeat(2000)}x`],
    [
      "indent-nested lists",
      Array.from({ length: 400 }, (_, i) => `${"  ".repeat(i)}- x`).join("\n"),
    ],
    ["10 KB of asterisks", "*".repeat(10_000)],
    ["10 KB of underscores", "_".repeat(10_000)],
    ["10 KB of backticks", "`".repeat(10_000)],
    ["10 KB of tildes", "~".repeat(10_000)],
    ["10 KB of open brackets", "[".repeat(10_000)],
    ["bracket-paren run", "[(".repeat(5_000)],
    ["nested emphasis words", "*a ".repeat(3_000)],
  ];
  it.each(nasty)("%s", (_n, src) => {
    const t0 = performance.now();
    let doc: ReturnType<typeof parseMarkdown> | undefined;
    expect(() => {
      doc = parseMarkdown(src);
    }).not.toThrow();
    expect(performance.now() - t0).toBeLessThan(2000);
    // Either parsed, or null (the caller shows plain text).
    expect(doc === null || Array.isArray(doc?.blocks)).toBe(true);
  });

  it("pathological text is refused before the parser sees it", () => {
    expect(parseMarkdown("*".repeat(10_000))).toBeNull();
    expect(isPathologicalMarkdown("*".repeat(DELIMITER_RUN_LIMIT + 1))).toBe(true);
    expect(isPathologicalMarkdown("*".repeat(DELIMITER_RUN_LIMIT))).toBe(false);
    expect(isPathologicalMarkdown("> ".repeat(65))).toBe(true);
    expect(isPathologicalMarkdown(`${" ".repeat(300)}x`)).toBe(true);
  });
  it("an ordinary answer is not pathological", () => {
    expect(
      isPathologicalMarkdown("# T\n\n**b** *e* `c`\n\n| a |\n|---|\n\n---\n\n> q\n\n- a\n  - b")
    ).toBe(false);
    expect(parseMarkdown("-".repeat(100))).not.toBeNull();
  });
});

describe("a text whose parse blows the budget stays plain while it grows", () => {
  it("is null once, and for every text that starts with it", () => {
    const base = "# slow budget probe\n\nsome text here";
    let t = 0;
    const spy = vi.spyOn(performance, "now").mockImplementation(() => {
      t += 400; // every reading is 400 ms after the last
      return t;
    });
    const state = { slowPrefix: null as string | null };
    expect(parseMarkdown(base, { streaming: true, budgetState: state })).toBeNull();
    spy.mockRestore();
    // Now fast again, but the text grew from the slow one: still plain.
    expect(parseMarkdown(`${base} and more`, { streaming: true, budgetState: state })).toBeNull();
    // Another renderer's state is its own: one slow frame does not poison it.
    expect(
      parseMarkdown(`${base} and more`, { streaming: true, budgetState: { slowPrefix: null } })
    ).not.toBeNull();
    // The finished text has no budget: it is parsed once.
    expect(parseMarkdown(`${base} and more`)).not.toBeNull();
    // An unrelated text parses.
    expect(
      parseMarkdown("# something else\n\nok", { streaming: true, budgetState: state })
    ).not.toBeNull();
  });
});

// Inputs where cutting at a blank line is NOT safe, or looks it: the segmented
// parse must equal the whole parse (every prefix of each is checked).
describe("segmented parse equals the whole parse on the tricky inputs", () => {
  const tricky = [
    "- item\n\n  ```js\n  a\n\n  b\n  ```\n\nafter",
    "> ```\n> code\n>\n> more\n> ```\n\nafter",
    "1. a\n\n   ~~~\n   x\n\n   y\n   ~~~\n\nz",
    "  ```\n  a\n\n  b\n  ```\n\ntail",
    "<div>\n\nstill html?\n\n</div>\n\npara",
    "<!-- c\n\nmore -->\n\npara",
    "<custom-tag>\n\ntext\n\n# h",
    "<?php\n\nx ?>\n\n# h",
    "[a]: https://x.example\n\n# h\n\nsee [a]",
    "see [a]\n\n# h\n\n- [a]: https://x.example\n\ntext",
    "> [a]: https://x.example\n\nsee [a] and [b][a]",
    "  [a]: https://x.example 'title'\n\ntext [a]",
    "text[^1]\n\n# h\n\n[^1]: note\n\n    more of the note\n\nend",
    "* a\n\n* b\n\n1. c\n\n2. d\n\npara",
    "text\n\n\t- tab list\n\n\t- two\n\npara",
    "> a\n\n> b\n\nc\n\n> d",
    "| a |\n|---|\n| 1 |\n\ntext | with | pipes\n\n| b |\n|---|",
    "para\n===\n\n# h\n\nsetext\n---\n\nx",
    "a\n\n    code\n\n    more\n\nb\n\n- [x] t\n\n  cont",
    "```\nopen\n\n# h\n\n[a]: x",
    "text ```inline``` more\n\n# h\n\nx",
  ];
  it.each(tricky.map((c, i) => [i, c] as const))("input %i, and every prefix", (_i, src) => {
    for (let n = 0; n <= src.length; n++) {
      const part = src.slice(0, n);
      expect(JSON.stringify(parseMarkdown(part))).toBe(JSON.stringify(parseMarkdownWhole(part)));
    }
  });

  it("random documents from a pool of risky lines", () => {
    const pool = [
      "# h",
      "para",
      "",
      "",
      "- a",
      "  - b",
      "  cont",
      "1. x",
      "> q",
      ">",
      "```",
      "~~~",
      "  ```",
      "- ```",
      "> ```",
      "    code",
      "<div>",
      "</div>",
      "<pre>",
      "[r]: https://e.example",
      "[^1]: n",
      "text [r] [^1]",
      "| a | b |",
      "|---|---|",
      "---",
      "===",
      "\ttab",
      "* b",
      "2. y",
    ];
    let seed = 12345;
    const rnd = () => {
      seed = (seed * 1103515245 + 12345) & 0x7fffffff;
      return seed / 0x7fffffff;
    };
    for (let k = 0; k < 400; k++) {
      const n = 3 + Math.floor(rnd() * 12);
      const lines = Array.from({ length: n }, () => pool[Math.floor(rnd() * pool.length)]);
      const src = lines.join("\n");
      expect(JSON.stringify(parseMarkdown(src)), JSON.stringify(src)).toBe(
        JSON.stringify(parseMarkdownWhole(src))
      );
    }
  }, 30_000);
});

describe("no regex over user text is quadratic", () => {
  const timed = (src: string) => {
    const t0 = performance.now();
    parseMarkdown(src);
    needsWholeParse(src);
    isPathologicalMarkdown(src);
    return performance.now() - t0;
  };
  it.each([
    ["'[\\n' x 50000 (100 KB)", "[\n".repeat(50_000)],
    ["'- [\\n' x 25000 (100 KB)", "- [\n".repeat(25_000)],
    ["'[x\\n' x 33000 (100 KB)", "[x\n".repeat(33_000)],
    ["'> [\\n' x 25000", "> [\n".repeat(25_000)],
  ])("%s", (_n, src) => {
    expect(timed(src)).toBeLessThan(500); // measured ~10-50 ms; generous
  });
});

describe("dense delimiters", () => {
  it("refuses a block with more delimiters than the cap, per block", () => {
    expect(isPathologicalMarkdown("*a".repeat(BLOCK_DELIMITER_LIMIT + 1))).toBe(true);
    // Many blocks, each below the cap, are fine however many there are in all.
    const blocks = Array.from({ length: 50 }, () => "*a ".repeat(100)).join("\n\n");
    expect(isPathologicalMarkdown(blocks)).toBe(false);
  });
  it("a dense but real table (40 rows of **bold** cells) is one block and still renders", () => {
    const row = (i: number) => `| **r${i}** | **a** | **b** | **c** |`;
    const table = [
      "| h1 | h2 | h3 | h4 |",
      "|---|---|---|---|",
      ...Array.from({ length: 40 }, (_, i) => row(i)),
    ].join("\n");
    expect(isPathologicalMarkdown(table)).toBe(false);
    const doc = parseMarkdown(table);
    expect(doc?.blocks[0]).toMatchObject({ type: "table" });
  });
});

describe("finished answers are parsed once", () => {
  it("returns the very same document for the same text", () => {
    const text = "# cached\n\nsome **text** here";
    expect(parseMarkdown(text)).toBe(parseMarkdown(text));
  });
});

describe("realistic answers are not mistaken for pathological ones", () => {
  const formatted = (src: string) => {
    expect(isPathologicalMarkdown(src)).toBe(false);
    expect(parseMarkdown(src)).not.toBeNull();
  };
  it("a 200-line code block in a fence (snake_case, [..], !)", () => {
    const code = Array.from(
      { length: 200 },
      (_, i) =>
        `    result_${i} = data_frame["col_${i}"].apply(lambda row_val: row_val[0] * scale_factor!)`
    ).join("\n");
    formatted(`Here:\n\n\`\`\`python\n${code}\n\`\`\`\n\nDone.`);
  });
  it("a 200-item bold/code/link bullet list with no blank lines", () => {
    formatted(
      Array.from(
        { length: 200 },
        (_, i) => `- **Step ${i}:** run \`cmd_${i}\` then check [log](https://x.example/${i})`
      ).join("\n")
    );
  });
  it("a 200-row table of bold / emphasis / link cells", () => {
    formatted(
      [
        "| Name | Status | Link |",
        "|---|---|---|",
        ...Array.from(
          { length: 200 },
          (_, i) => `| **Item ${i}** | _ok_ | [doc](https://x.example/${i}) |`
        ),
      ].join("\n")
    );
  });
  it("snake_case words are not delimiters", () => {
    formatted(Array.from({ length: 400 }, (_, i) => `some_var_${i} other_name_${i}`).join(" "));
  });
  it("a realistic multi-level outline stays formatted", () => {
    const lines: string[] = [];
    for (let i = 0; i < 500; i++) {
      lines.push(
        `- Topic number ${i} with detail`,
        `  - Subtopic text ${i} and more`,
        `    - Detail line ${i} with words`
      );
    }
    formatted(lines.join("\n"));
  }, 60_000); // ~47 KB of nested items: slow under a loaded box, so no default 5 s limit
});

describe("setext and tiny-line inputs", () => {
  const quick = (src: string) => {
    const t0 = performance.now();
    const r = parseMarkdown(src);
    return { ms: performance.now() - t0, r };
  };
  it("'a\\n-\\n' x 8000 and 'a\\n=\\n' x 25000 return plain text quickly", () => {
    for (const src of ["a\n-\n".repeat(8000), "a\n=\n".repeat(25000), "ab\n==\n".repeat(4000)]) {
      const { ms, r } = quick(src);
      expect(r).toBeNull();
      expect(ms).toBeLessThan(500);
    }
  });
  it("nested tiny lists past the short-line cap are plain; a few are fine", () => {
    const { ms, r } = quick("- a\n  - b\n    - c\n".repeat(4000));
    expect(r).toBeNull();
    expect(ms).toBeLessThan(500);
    expect(parseMarkdown("- a\n  - b\n    - c\n".repeat(50))).not.toBeNull();
  });
  it("a few setext headings and a thematic break after a blank line are fine", () => {
    expect(parseMarkdown("Title\n=====\n\nSub\n---\n\ntext\n\n---\n\nend")).not.toBeNull();
  });
  it("a fake table (header/delimiter cell counts differ) is not treated as one", () => {
    const src = `${"|*a|*a|*a|\n|-|\n"}${"|*a|*a|*a|\n".repeat(400)}`;
    expect(isPathologicalMarkdown(src)).toBe(true);
  });
});

describe("pre-scan bypasses closed", () => {
  const plainFast = (src: string) => {
    expect(isPathologicalMarkdown(src)).toBe(true);
    const t0 = performance.now();
    expect(parseMarkdown(src)).toBeNull();
    expect(performance.now() - t0).toBeLessThan(500);
  };
  it("an ordered line that cannot interrupt a paragraph does not reset the run", () => {
    plainFast(`x\n${Array.from({ length: 45 }, () => `2. ${"*a".repeat(445)}`).join("\n")}`);
  });
  it("a fence opened inside a list item ends where the item does", () => {
    plainFast(`- a\n\n  \`\`\`\n${"*a".repeat(10_000)}`);
    plainFast(`- a\n\n  \`\`\`\n${Array.from({ length: 100 }, () => "*a".repeat(100)).join("\n")}`);
  });
  it("setext underlines are counted across the whole document", () => {
    plainFast(`[x]: http://y\n\n${"a\n-\n\n".repeat(4000)}`);
  });
  it("a fake table (cell counts differ) is not a table", () => {
    plainFast(
      `x\n|a|b|\n|-|\n${Array.from({ length: 45 }, () => `|${"*a".repeat(445)}|`).join("\n")}`
    );
  });
  it("table-shaped rows after a list item or quote are paragraph text, not a table", () => {
    const rows = Array.from({ length: 45 }, () => `|${"*a".repeat(445)}|`).join("\n");
    for (const lead of ["- note", "> note", "1. note"]) {
      plainFast(`${lead}\n|a|b|\n|-|-|\n${rows}`);
    }
  });
  it("a table that interrupts a paragraph (micromark allows it) stays formatted", () => {
    const rows = Array.from(
      { length: 125 },
      (_, i) => `| **Item ${i}** | [doc](https://x.example/${i}) |`
    );
    const src = ["Results:", "| a | b |", "|---|---|", ...rows].join("\n");
    expect(isPathologicalMarkdown(src)).toBe(false);
    expect(parseMarkdown(src)).not.toBeNull();
  });
  it("real lists, code in lists and a few setext headings still render", () => {
    expect(
      isPathologicalMarkdown("1. a\n2. b\n3. c\n\n- x\n  ```js\n  let a_b = [1];\n  ```\n- y")
    ).toBe(false);
    expect(isPathologicalMarkdown("Title\n=====\n\nSub\n---\n\n[x]: http://y")).toBe(false);
  });
});
