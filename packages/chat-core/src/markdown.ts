// The Markdown an assistant answer is written in, parsed to a
// SAFE tree that every surface draws with its own components (React DOM in
// `chat-ui`; the admin panel and the mobile app reuse this file unchanged).
//
// Pure and platform-free: no DOM, no React, no `URL` global needed. The only
// thing this module hands a renderer is the allow-listed tree below — never an
// mdast node — so a renderer cannot draw what the allow-list dropped:
//
//   - Raw HTML is never an element: an `html` node becomes literal text.
//   - An image is never a node at all: `![alt](url)` becomes its alt text, or
//     the bare URL as plain text when the alt is empty (a prompt-injected
//     image URL is an exfiltration channel — it must never be fetched).
//   - A link keeps only an `https:`, `http:` or `mailto:` address
//     (`safeHref`); any other scheme, a relative or protocol-relative URL, and
//     anything with a space or control character in it becomes plain text.
//   - Any node type not listed here renders its text content only.
import type {
  Blockquote,
  Code,
  Definition,
  Heading,
  List,
  ListItem,
  Nodes,
  Paragraph,
  PhrasingContent,
  Root,
  Table,
  TableRow,
} from "mdast";
import { fromMarkdown } from "mdast-util-from-markdown";
import { gfmFromMarkdown } from "mdast-util-gfm";
import { gfm } from "micromark-extension-gfm";

/** Inline content. `text` also carries what the allow-list turned into text. */
export type MdInline =
  | { type: "text"; value: string }
  | { type: "strong"; children: MdInline[] }
  | { type: "emphasis"; children: MdInline[] }
  | { type: "delete"; children: MdInline[] }
  | { type: "inlineCode"; value: string }
  | { type: "break" }
  | {
      type: "link";
      /** The checked address, safe to put in an `href`. */
      href: string;
      children: MdInline[];
      /**
       * The address's host, set exactly when the link text is not the address
       * itself, so a renderer can show `Q3 report (example.com)` — the text
       * cannot disguise where the link goes. A `mailto:` link's is the mailbox.
       */
      host: string | null;
    };

export type MdAlign = "left" | "right" | "center" | null;

export interface MdListItem {
  /** `true` / `false` for a task-list item, `null` for a plain one. */
  checked: boolean | null;
  children: MdBlock[];
}

export type MdBlock =
  | { type: "paragraph"; children: MdInline[] }
  /** `depth` 1–4: deeper headings (5, 6) are drawn as 4. */
  | { type: "heading"; depth: 1 | 2 | 3 | 4; children: MdInline[] }
  | { type: "list"; ordered: boolean; start: number | null; items: MdListItem[] }
  | { type: "blockquote"; children: MdBlock[] }
  | { type: "code"; lang: string | null; value: string }
  | { type: "thematicBreak" }
  | { type: "table"; align: MdAlign[]; head: MdInline[][]; rows: MdInline[][][] };

export interface MdDocument {
  blocks: MdBlock[];
}

/**
 * Past this many characters an answer is not parsed (`parseMarkdown` returns
 * `null`; the renderer shows it as plain text): a cap on the work one message
 * can cost every client.
 */
export const MAX_MARKDOWN_CHARS = 200_000;

/** Block nesting (lists in quotes in lists …) beyond this flattens to text. */
const MAX_BLOCK_DEPTH = 12;
/** Inline nesting (emphasis in emphasis …) beyond this flattens to text. */
const MAX_INLINE_DEPTH = 12;

const ALLOWED_SCHEMES = new Set(["https", "http", "mailto"]);
const SCHEME = /^([a-zA-Z][a-zA-Z0-9+.-]*):/;
// A space, any control character (C0, DEL, C1) or a line/paragraph separator
// anywhere in an address: a browser strips tabs and newlines inside a scheme
// ("java\tscript:"), so such an address is refused rather than judged.
// `\p{Cf}` (format characters) refuses bidi overrides (RLO, LRI...) and
// zero-width characters, which can reorder or hide part of a shown address.
// biome-ignore lint/suspicious/noControlCharactersInRegex: that is the point
const UNSAFE_URL_CHARS = /[\s\p{Cf}\u0000-\u001f\u007f-\u009f\u2028\u2029]/u;

/**
 * The address to put in an `href`, or `null` when it must not become a link:
 * only `https:`, `http:` and `mailto:` pass. Everything else — `javascript:`
 * in any case, `data:`, `file:`, `vbscript:`, an app-internal scheme, a
 * relative or protocol-relative URL — is `null`. (An entity-encoded scheme is
 * already decoded by the parser before this runs.)
 */
export function safeHref(raw: string): string | null {
  const url = raw.trim();
  if (url === "" || UNSAFE_URL_CHARS.test(url)) return null;
  const m = SCHEME.exec(url);
  if (!m || !ALLOWED_SCHEMES.has(m[1].toLowerCase())) return null;
  const scheme = m[1].toLowerCase();
  if (scheme === "mailto") return url.length > "mailto:".length ? url : null;
  // http(s) needs an authority: `https:evil` / `https:/x` are not web links.
  if (!url.slice(m[0].length).startsWith("//")) return null;
  // `https://good.example@evil.example/` shows the wrong site first: an
  // address with user info is refused (plain text), never judged.
  if (authorityOf(url).includes("@")) return null;
  return hostOf(url) === "" ? null : url;
}

/** The authority of an http(s) address as written: between `//` and the first `/`, `?` or `#`. */
function authorityOf(href: string): string {
  const m = SCHEME.exec(href);
  if (!m) return "";
  return href.slice(m[0].length).replace(/^\/\//, "").split(/[/?#]/, 1)[0];
}

/** The host as written (lowercased, user info dropped): what `hostOf` is compared with. */
export function writtenHostOf(href: string): string {
  const authority = authorityOf(href);
  return authority.slice(authority.lastIndexOf("@") + 1).toLowerCase();
}

/** The host a link goes to (`example.com`, `host:8080`; a mailbox for `mailto:`), `""` when none. */
export function hostOf(href: string): string {
  const m = SCHEME.exec(href);
  if (!m) return "";
  if (m[1].toLowerCase() === "mailto") {
    const rest = href.slice(m[0].length);
    const mailbox = rest.split("?")[0];
    try {
      return decodeURIComponent(mailbox).toLowerCase();
    } catch {
      return mailbox.toLowerCase();
    }
  }
  const host = writtenHostOf(href);
  // Show the form the browser connects to (punycode for a non-ASCII name,
  // which exposes a look-alike domain) where the `URL` global exists; the
  // manual host above is the fallback where it does not (e.g. React Native).
  if (typeof URL === "function") {
    try {
      const parsed = new URL(href).host;
      if (parsed) return parsed;
    } catch {
      // keep the manual host
    }
  }
  return host;
}

/** An address reduced to compare with link text: no scheme, no trailing slash. */
function bare(s: string): string {
  return s
    .trim()
    .toLowerCase()
    .replace(/^(https?:\/\/|mailto:)/, "")
    .replace(/\/+$/, "");
}

function inlineText(nodes: MdInline[]): string {
  let out = "";
  for (const n of nodes) {
    if (n.type === "text" || n.type === "inlineCode") out += n.value;
    else if (n.type === "break") out += "\n";
    else out += inlineText(n.children);
  }
  return out;
}

/**
 * The text content of any mdast node (what an unlisted node renders).
 * Iterative: an answer can nest containers thousands deep, and recursing
 * over them would overflow the stack.
 */
function nodeText(root: Nodes): string {
  const out: string[] = [];
  const stack: { children: Nodes[]; i: number; sep: boolean }[] = [];
  const visit = (n: Nodes) => {
    if ("value" in n && typeof n.value === "string") out.push(n.value);
    else if (n.type === "image" || n.type === "imageReference") out.push(n.alt ?? "");
    else if ("children" in n) {
      const children = n.children as Nodes[];
      // Blocks inside an unlisted container read as separate lines.
      stack.push({ children, i: 0, sep: children.some((c) => isBlock(c)) });
    }
  };
  visit(root);
  while (stack.length > 0) {
    const f = stack[stack.length - 1];
    if (f.i >= f.children.length) {
      stack.pop();
      continue;
    }
    if (f.sep && f.i > 0) out.push("\n");
    visit(f.children[f.i++]);
  }
  return out.join("");
}

function isBlock(node: Nodes): boolean {
  switch (node.type) {
    case "paragraph":
    case "heading":
    case "list":
    case "listItem":
    case "blockquote":
    case "code":
    case "thematicBreak":
    case "table":
    case "tableRow":
    case "footnoteDefinition":
    case "html":
    case "definition":
    case "yaml":
      return true;
    default:
      return false;
  }
}

function text(value: string): MdInline {
  return { type: "text", value };
}

/** Merge neighbouring text nodes so a renderer draws fewer spans. */
function merge(nodes: MdInline[]): MdInline[] {
  const out: MdInline[] = [];
  for (const n of nodes) {
    const last = out[out.length - 1];
    if (n.type === "text" && last?.type === "text") last.value += n.value;
    else out.push(n);
  }
  return out;
}

interface Ctx {
  definitions: Map<string, string>;
}

function inlines(nodes: PhrasingContent[], ctx: Ctx, depth: number): MdInline[] {
  const out: MdInline[] = [];
  for (const node of nodes) out.push(...inline(node, ctx, depth));
  return merge(out);
}

function inline(node: PhrasingContent, ctx: Ctx, depth: number): MdInline[] {
  if (depth > MAX_INLINE_DEPTH) return [text(nodeText(node))];
  switch (node.type) {
    case "text":
      return [text(node.value)];
    case "strong":
    case "emphasis":
    case "delete":
      return [{ type: node.type, children: inlines(node.children, ctx, depth + 1) }];
    case "inlineCode":
      return [{ type: "inlineCode", value: node.value }];
    case "break":
      return [{ type: "break" }];
    case "link":
      return link(node.url, node.children, ctx, depth);
    case "linkReference": {
      const url = ctx.definitions.get(normaliseId(node.identifier));
      // No definition: CommonMark leaves the brackets as text.
      if (url === undefined) return inlines(node.children, ctx, depth + 1);
      return link(url, node.children, ctx, depth);
    }
    case "image":
      // Never loaded. The alt text, or the bare address as plain text.
      return [text(node.alt || node.url)];
    case "imageReference":
      return [text(node.alt || ctx.definitions.get(normaliseId(node.identifier)) || "")];
    case "html":
      // Raw HTML is shown as written, never drawn.
      return [text(node.value)];
    default:
      // footnoteReference, and anything else a parser extension may add.
      return [text(nodeText(node))];
  }
}

function link(url: string, children: PhrasingContent[], ctx: Ctx, depth: number): MdInline[] {
  const inner = inlines(children, ctx, depth + 1);
  const href = safeHref(url);
  if (href === null) {
    // Plain text: what the author wrote as the link's text. An empty text
    // (`[](javascript:x)`) shows nothing rather than the refused address.
    return inner;
  }
  const host = hostOf(href);
  const shown = inlineText(inner);
  // The suffix is dropped only when the text IS the address and the host the
  // browser connects to (punycode form) is the host as written: a look-alike
  // Unicode domain keeps its suffix.
  const sameAsAddress = bare(shown) === bare(href) && host === writtenHostOf(href);
  return [
    {
      type: "link",
      href,
      children: inner.length > 0 ? inner : [text(href)],
      host: sameAsAddress ? null : host,
    },
  ];
}

function normaliseId(id: string): string {
  return id.trim().toLowerCase();
}

function listItem(item: ListItem, ctx: Ctx, depth: number): MdListItem {
  return {
    checked: typeof item.checked === "boolean" ? item.checked : null,
    children: blocks(item.children as Nodes[], ctx, depth + 1),
  };
}

function cells(row: TableRow, ctx: Ctx): MdInline[][] {
  return row.children.map((cell) => inlines(cell.children, ctx, 1));
}

function blocks(nodes: Nodes[], ctx: Ctx, depth: number): MdBlock[] {
  const out: MdBlock[] = [];
  for (const node of nodes) out.push(...block(node, ctx, depth));
  return out;
}

function paragraphOf(value: string): MdBlock[] {
  return value === "" ? [] : [{ type: "paragraph", children: [text(value)] }];
}

function block(node: Nodes, ctx: Ctx, depth: number): MdBlock[] {
  if (depth > MAX_BLOCK_DEPTH) return paragraphOf(nodeText(node));
  switch (node.type) {
    case "paragraph":
      return [{ type: "paragraph", children: inlines((node as Paragraph).children, ctx, 1) }];
    case "heading": {
      const h = node as Heading;
      return [
        {
          type: "heading",
          depth: Math.min(h.depth, 4) as 1 | 2 | 3 | 4,
          children: inlines(h.children, ctx, 1),
        },
      ];
    }
    case "list": {
      const l = node as List;
      return [
        {
          type: "list",
          ordered: l.ordered === true,
          start: l.ordered === true ? (l.start ?? 1) : null,
          items: l.children.map((i) => listItem(i, ctx, depth)),
        },
      ];
    }
    case "blockquote":
      return [
        { type: "blockquote", children: blocks((node as Blockquote).children, ctx, depth + 1) },
      ];
    case "code": {
      const c = node as Code;
      return [{ type: "code", lang: c.lang ? c.lang : null, value: c.value }];
    }
    case "thematicBreak":
      return [{ type: "thematicBreak" }];
    case "table": {
      const t = node as Table;
      const [head, ...rest] = t.children;
      if (!head) return [];
      return [
        {
          type: "table",
          align: (t.align ?? []).map((a) => a ?? null),
          head: cells(head, ctx),
          rows: rest.map((r) => cells(r, ctx)),
        },
      ];
    }
    case "html":
      // Raw HTML is shown as written, never drawn.
      return paragraphOf(node.value);
    case "definition":
      // Consumed when a `[text][id]` reference resolves; shows nothing itself.
      return [];
    case "footnoteDefinition":
      return blocks(node.children, ctx, depth + 1);
    default:
      // An unlisted node: its text content only.
      return paragraphOf(nodeText(node));
  }
}

function collectDefinitions(root: Root): Map<string, string> {
  const map = new Map<string, string>();
  const walk = (nodes: Nodes[], depth: number) => {
    for (const n of nodes) {
      if (n.type === "definition") {
        const id = normaliseId((n as Definition).identifier);
        // The first definition of an id wins (CommonMark).
        if (!map.has(id)) map.set(id, (n as Definition).url);
      } else if ("children" in n && depth < MAX_BLOCK_DEPTH * 2) {
        walk(n.children as Nodes[], depth + 1);
      }
    }
  };
  walk(root.children, 0);
  return map;
}

/** Parse `source` as ONE document: the reference result `parseMarkdown` is checked against. */
export function parseMarkdownWhole(source: string): MdDocument | null {
  try {
    const root: Root = fromMarkdown(source, {
      extensions: [gfm()],
      mdastExtensions: [gfmFromMarkdown()],
    });
    const ctx: Ctx = { definitions: collectDefinitions(root) };
    return { blocks: blocks(root.children, ctx, 1) };
  } catch {
    // Anything the parser or the conversion cannot take: plain text.
    return null;
  }
}

// ---- Inputs not worth parsing ------------------------------------------------
//
// micromark can take seconds on a few KB of delimiters (10 KB of `*` took
// ~6.7 s) and a streamed answer is re-parsed on every frame, so text no real
// answer is made of is shown as plain text instead (`parseMarkdown` -> null).

/** A run of one delimiter character longer than this is not an answer's Markdown. */
export const DELIMITER_RUN_LIMIT = 128;
/** Nested containers (`> > > …`, `- - - …`) deeper than this are not either. */
export const CONTAINER_NESTING_LIMIT = 64;
/** A line indented more than this is not either (it would nest lists that deep). */
export const INDENT_LIMIT = 256;
/**
 * More costly inline delimiters (`* _ ~ \` [ ]`, `_` only at a word edge, `!`
 * only before `[`) than this in one inline run (a paragraph, heading, table row or
 * list item, outside fenced code): micromark resolves emphasis per block in time that grows with the square
 * of the delimiter count (`*a` x 10 000 took 1 s, x 20 000 4 s, x 40 000 25 s), and
 * a synchronous parse cannot be interrupted, so such text is shown as plain text.
 * A 40-row table of `**bold**` cells (~640) is far below it.
 */
export const BLOCK_DELIMITER_LIMIT = 1000;
/** One whole parse taking longer than this (ms) shows the growing answer as plain text. */
export const PARSE_BUDGET_MS = 250;

const DELIMITER_RUN = new RegExp(`([*_~\`<!\\]])\\1{${DELIMITER_RUN_LIMIT},}`);
// Mixed openers: `[(`, `[[(`, `([` … in one unbroken run.
const OPENER_RUN = new RegExp(`[\\[(]{${DELIMITER_RUN_LIMIT + 1},}`);
// Nested containers, markers mixed: a `>` needs no space after it, the others do
// (a bare `---` or `|------|` is not nesting). Each marker starts with a different
// character, so the run has one way to match: no backtracking blow-up.
const CONTAINER_RUN = new RegExp(
  `(?:>[ \\t]*|(?:[*+-]|\\d{1,9}[.)])[ \\t]+){${CONTAINER_NESTING_LIMIT + 1},}`
);
const DEEP_INDENT = new RegExp(`^[ \\t]{${INDENT_LIMIT + 1},}\\S`, "m");

// The scan below follows micromark's own units: inline attention (emphasis,
// links, code spans) is resolved per paragraph / heading / table row / list
// item, so delimiters are counted per such run, not per blank-line block.
const FENCE_LINE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
// A list item WITH content: the only kind that can interrupt a paragraph. A bullet
// does; an ordered item only when it starts at 1 (or follows a blank line / an item).
const BULLET_ITEM = /^[ \t>]*[-+*][ \t]+\S/;
const ORDERED_ITEM = /^[ \t>]*(\d{1,9})[.)][ \t]+\S/;
const ANY_ITEM = /^[ \t>]*(?:[-+*]|\d{1,9}[.)])[ \t]/;
const ATX_HEADING = /^ {0,3}#{1,6}(?:[ \t]|$)/;
const SETEXT_UNDERLINE = /^ {0,3}(?:=+|-+)[ \t]*$/;
const LEADING_MARKERS = /^[ \t>]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*/;
const DELIMITER_CELL = /^[ \t]*:?-+:?[ \t]*$/;

/** More setext underline lines than this anywhere in a text: plain text (a document with that many is not an answer). */
export const SETEXT_LIMIT = 256;
/** More lines of at most `SHORT_LINE_CHARS` characters than this in one blank-line-free block: plain text. */
export const SHORT_LINE_LIMIT = 2000;
const SHORT_LINE_CHARS = 6;

function isAlnum(c: string | undefined): boolean {
  return c !== undefined && /[A-Za-z0-9]/.test(c);
}

/** The delimiters on a line that cost micromark time: `_` only at a word edge, `!` only before `[`. */
function countDelimiters(line: string): number {
  let n = 0;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (c === "*" || c === "~" || c === "`" || c === "[" || c === "]") n++;
    else if (c === "_") {
      if (!(isAlnum(line[i - 1]) && isAlnum(line[i + 1]))) n++;
    } else if (c === "!" && line[i + 1] === "[") n++;
  }
  return n;
}

function tableCells(line: string): string[] {
  const t = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return t.split(/(?<!\\)\|/);
}

/**
 * One O(n) pass over the lines, outside fenced code (code is never inline-
 * resolved): refuses text whose inline runs, setext underlines or tiny lines
 * would make micromark's superlinear passes take seconds.
 */
function leadingSpaces(line: string): number {
  let n = 0;
  while (n < line.length && (line[n] === " " || line[n] === "\t")) n++;
  return n;
}

function exceedsInlineBudget(source: string): boolean {
  let fence: { close: RegExp; indent: number } | null = null;
  let run = 0;
  let setext = 0; // document-wide: a whole-document parse pays for all of them
  let shortLines = 0;
  let prevBlank = true;
  let inContainer = false; // since the last blank line: inside a list item or quote (lazy continuation)
  let prevWasItem = false;
  let prevLine = "";
  let inTable = false;
  for (const line of source.split("\n")) {
    if (fence) {
      const closes = fence.close.test(line);
      // A fence opened inside a container ends when the container does: at the
      // first non-blank line indented less than the fence was.
      const endsWithContainer =
        fence.indent > 0 && line.trim() !== "" && leadingSpaces(line) < fence.indent;
      if (closes || endsWithContainer) {
        fence = null;
        prevBlank = true;
        inContainer = false;
        inContainer = false;
        prevWasItem = false;
        prevLine = "";
        if (closes) continue;
      } else {
        continue;
      }
    }
    if (line.trim() === "") {
      run = 0;
      shortLines = 0;
      prevBlank = true;
      inContainer = false;
      prevWasItem = false;
      prevLine = "";
      inTable = false;
      continue;
    }
    const open = FENCE_LINE.exec(line);
    if (open && !(open[1][0] === "`" && open[2].includes("`"))) {
      fence = {
        close: new RegExp(`^ {0,3}${open[1][0]}{${open[1].length},}[ \\t]*$`),
        indent: leadingSpaces(line),
      };
      run = 0;
      prevBlank = true;
      inContainer = false;
      prevWasItem = false;
      prevLine = "";
      inTable = false;
      continue;
    }
    if (!prevBlank && SETEXT_UNDERLINE.test(line) && ++setext > SETEXT_LIMIT) return true;
    if (line.replace(LEADING_MARKERS, "").replace(/\s/g, "").length <= SHORT_LINE_CHARS) {
      if (++shortLines > SHORT_LINE_LIMIT) return true;
    }
    // A table starts at a pipe-bearing header line followed by a delimiter row
    // with the same number of cells (GFM); each row after it is its own run. Not
    // inside a list item or quote: there the rows are lazy paragraph continuation.
    if (!inTable && !inContainer && line.includes("|") && prevLine.includes("|")) {
      const cells = tableCells(line);
      if (
        cells.every((c) => DELIMITER_CELL.test(c)) &&
        cells.length === tableCells(prevLine).length
      ) {
        inTable = true;
        run = 0;
      }
    }
    const ordered = ORDERED_ITEM.exec(line);
    const startsItem: boolean =
      BULLET_ITEM.test(line) ||
      (ordered !== null && (prevBlank || prevWasItem || ordered[1] === "1"));
    if (inTable || startsItem || ATX_HEADING.test(line)) run = 0;
    run += countDelimiters(line);
    if (run > BLOCK_DELIMITER_LIMIT) return true;
    if (startsItem || /^[ \t]*>/.test(line)) inContainer = true;
    prevBlank = false;
    prevWasItem = startsItem || (prevWasItem && ANY_ITEM.test(line));
    prevLine = line;
  }
  return false;
}

/** True for text that must not reach the parser (see above). */
export function isPathologicalMarkdown(source: string): boolean {
  return (
    DELIMITER_RUN.test(source) ||
    OPENER_RUN.test(source) ||
    CONTAINER_RUN.test(source) ||
    DEEP_INDENT.test(source) ||
    exceedsInlineBudget(source)
  );
}

// ---- Segmented parsing --------------------------------------------------------
//
// micromark's cost also grows faster than linearly with the number of blocks in
// one document (~0.3 s for a 20 KB answer of many short blocks). So a document
// is cut into segments at points where a new top-level block certainly starts
// (below), each segment is parsed on its own, and a finished segment's result
// is kept: while an answer streams only its last segment is parsed again.
//
// Where a cut is not CERTAINLY safe the whole text is parsed as one document
// (`needsWholeParse`): every kind of construct that reaches across blocks or
// that the cut rule does not model.
const WHOLE_PARSE_TRIGGERS: RegExp[] = [
  // link reference and footnote definitions (they reach across blocks), at any
  // indent or after a quote / list marker
  // (the label is bounded and stays on one line: an unbounded class that can
  // cross lines made this quadratic; a label over 999 characters is not one)
  /^[ \t>\-+*\d.)]*\[(?:\\.|[^\]\\\n]){0,999}\]:/m,
  // every kind of HTML block (some run across blank lines)
  /^ {0,3}<[A-Za-z!?/]/m,
  // a fence that is not at column 0: indented, or inside a list item / quote
  /^[^\n`~][^\n]*(?:`{3,}|~{3,})/m,
];

/**
 * True when the text must be parsed as one document. Exported so a renderer
 * can throttle those (more costly) re-parses while an answer streams.
 */
export function needsWholeParse(source: string): boolean {
  return WHOLE_PARSE_TRIGGERS.some((re) => re.test(source));
}

const FENCE_OPEN = /^(`{3,}|~{3,})/;
// A line that cannot continue a previous block when it follows a blank line:
// it starts in column 0 with something other than a space, a list marker
// (`-`, `+`, `*`, `1.`, `1)`) or a tab. (`>` starts a NEW quote after a blank
// line, a heading or a paragraph is a new block, a table too.)
const CANNOT_CONTINUE = /^(?![ \t]|[-+*]|\d{1,9}[.)])\S/;

/** Where a new top-level block certainly starts: line indexes into `lines`. */
function cutPoints(lines: string[]): number[] {
  const cuts: number[] = [];
  let fence: { close: RegExp } | null = null;
  let blankBefore = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fence) {
      if (fence.close.test(line)) fence = null;
      blankBefore = false;
      continue;
    }
    if (line.trim() === "") {
      blankBefore = true;
      continue;
    }
    if (blankBefore && CANNOT_CONTINUE.test(line)) cuts.push(i);
    blankBefore = false;
    const open = FENCE_OPEN.exec(line);
    if (open && !(open[1][0] === "`" && line.slice(open[0].length).includes("`"))) {
      fence = { close: new RegExp(`^ {0,3}${open[1][0]}{${open[1].length},}[ \\t]*$`) };
    }
  }
  return cuts;
}

const SEGMENT_CACHE_MAX_CHARS = 400_000;
const segmentCache = new Map<string, MdBlock[]>();
let segmentCacheChars = 0;

// Finished texts parse once per session, not once per mount: a small LRU of
// results (null included) keyed on the exact text.
const RESULT_CACHE_MAX_ENTRIES = 16;
// The bound is on the TEXT; the cached trees are several times larger, so keep it small.
const RESULT_CACHE_MAX_CHARS = 200_000;
const resultCache = new Map<string, MdDocument | null>();
let resultCacheChars = 0;

function cachedResult(source: string): { doc: MdDocument | null } | undefined {
  if (!resultCache.has(source)) return undefined;
  const doc = resultCache.get(source) ?? null;
  resultCache.delete(source); // most recently used goes last
  resultCache.set(source, doc);
  return { doc };
}

function rememberResult(source: string, doc: MdDocument | null): void {
  resultCache.set(source, doc);
  resultCacheChars += source.length;
  while (
    resultCache.size > RESULT_CACHE_MAX_ENTRIES ||
    (resultCacheChars > RESULT_CACHE_MAX_CHARS && resultCache.size > 1)
  ) {
    const oldest = resultCache.keys().next().value as string;
    resultCache.delete(oldest);
    resultCacheChars -= oldest.length;
  }
}

function now(): number {
  return typeof performance === "object" ? performance.now() : Date.now();
}

function parseSegment(seg: string, budget: boolean): MdBlock[] | null {
  const hit = segmentCache.get(seg);
  if (hit) return hit;
  const started = now();
  const doc = parseMarkdownWhole(seg);
  if (doc === null) return null;
  if (budget && now() - started > PARSE_BUDGET_MS) return null;
  if (segmentCacheChars + seg.length > SEGMENT_CACHE_MAX_CHARS) {
    segmentCache.clear();
    segmentCacheChars = 0;
  }
  segmentCache.set(seg, doc.blocks);
  segmentCacheChars += seg.length;
  return doc.blocks;
}

function parseWholeWithin(source: string, budget: boolean): MdDocument | null {
  const started = now();
  const doc = parseMarkdownWhole(source);
  return doc !== null && (!budget || now() - started <= PARSE_BUDGET_MS) ? doc : null;
}

function parseSegmented(source: string, budget: boolean): MdDocument | null {
  if (needsWholeParse(source)) return parseWholeWithin(source, budget);
  const lines = source.split("\n");
  const cuts = cutPoints(lines);
  if (cuts.length === 0) return parseWholeWithin(source, budget);
  const out: MdBlock[] = [];
  let from = 0;
  for (const cut of [...cuts, lines.length]) {
    const parsed = parseSegment(lines.slice(from, cut).join("\n"), budget);
    if (parsed === null) return null;
    out.push(...parsed);
    from = cut;
  }
  return { blocks: out };
}

/** What a streaming renderer keeps between its parses (one per renderer, never shared). */
export interface ParseBudgetState {
  /** The last text whose parse blew `PARSE_BUDGET_MS`: any text that grows from it is plain. */
  slowPrefix: string | null;
}

export interface ParseOptions {
  /**
   * The text is a streaming answer that will be parsed again on the next frame:
   * a parse over `PARSE_BUDGET_MS` makes it (and any text that grows from it)
   * plain, so the stream never re-pays it. A finished text is parsed once and
   * has no budget. Default false.
   */
  streaming?: boolean;
  /** Where a streaming renderer remembers a slow text (see `ParseBudgetState`). */
  budgetState?: ParseBudgetState;
}

/**
 * Parse an assistant answer (CommonMark plus GFM tables, strikethrough, task
 * lists and autolinks) into the safe tree. Never throws: it returns `null`
 * — and the caller shows the raw text — for text past `MAX_MARKDOWN_CHARS`,
 * text no real answer is made of (`isPathologicalMarkdown`), anything the
 * parser cannot take, and (`streaming`) a text whose parse blew
 * `PARSE_BUDGET_MS`. Half-written syntax (an unclosed fence, a table cut
 * mid-row, a lone `**`) parses as what it is so far. The blocks of an
 * unchanged segment are the same objects as last time (a renderer can skip
 * them by identity).
 */
export function parseMarkdown(source: string, options: ParseOptions = {}): MdDocument | null {
  const budget = options.streaming === true;
  const state = options.budgetState;
  if (source.length > MAX_MARKDOWN_CHARS) return null;
  if (budget && state?.slowPrefix != null && source.startsWith(state.slowPrefix)) return null;
  if (!budget) {
    const hit = cachedResult(source);
    if (hit !== undefined) return hit.doc;
  }
  try {
    const pathological = isPathologicalMarkdown(source);
    const doc = pathological ? null : parseSegmented(source, budget);
    if (doc === null && budget && state && !pathological) {
      state.slowPrefix = source;
    }
    if (!budget) rememberResult(source, doc);
    return doc;
  } catch {
    return null;
  }
}

/** The plain text of an inline run (a cell, a heading) — for labels and tests. */
export function plainText(nodes: MdInline[]): string {
  return inlineText(nodes);
}
