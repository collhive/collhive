import type { ToolCalledPayload, ToolConfirmPayload } from "@collhive/types";

/**
 * A tool call's arguments in the Detailed view's trace. One copy for
 * the web, desktop and mobile TracePanel. The panel draws the `arguments` the payload
 * holds (the redacted form for built-in tools and for `tool_confirm`) and never
 * re-derives anything; Copy event still copies the payload as recorded.
 *
 * Two forms: a one-line `key=value` rendering (per value and whole line budgets) for
 * the row, and a pretty-printed JSON block (capped) for the disclosure under it. A
 * value whose key looks like a secret draws as `••••` at any depth.
 */

/** Longest a single value draws on the row, before its trailing "…". */
export const TOOL_ARGS_VALUE_BUDGET = 60;
/** Longest the whole `key=value` line draws, before keys are left out. */
export const TOOL_ARGS_LINE_BUDGET = 120;
/** Longest the expanded block is, before its trailing "…". */
export const TOOL_ARGS_BLOCK_BUDGET = 20_000;
/** What a secret-looking value draws as. */
export const TOOL_ARGS_MASK = "••••";
/** What a value that cannot be serialised draws as. */
export const TOOL_ARGS_UNSERIALISABLE = "[unserialisable]";

/** "{n} more argument(s) not shown" for the arguments a card or row leaves out. */
export function moreArgumentsText(n: number): string {
  return `${n} more ${n === 1 ? "argument" : "arguments"} not shown`;
}

/** Normalised (lower-cased, no `_` or `-`) key endings that mask the value. */
const SECRET_KEY_ENDINGS = [
  "password",
  "passwd",
  "secret",
  "token",
  "apikey",
  "authorization",
  "credential",
  "credentials",
  "privatekey",
  "cookie",
];

/** Whether a key name marks its value as a secret (`access_token` yes, `max_tokens` no). */
export function isSecretArgKey(key: string): boolean {
  const k = key.toLowerCase().replace(/[_-]/g, "");
  return SECRET_KEY_ENDINGS.some((ending) => k.endsWith(ending));
}

function cut(text: string, budget: number): string {
  return text.length > budget ? `${text.slice(0, budget)}…` : text;
}

/** A plain, non-empty-keyed object, or null (anything else is "no arguments"). */
function argEntries(args: unknown): [string, unknown][] | null {
  if (args === null || typeof args !== "object" || Array.isArray(args)) return null;
  const entries = Object.entries(args as Record<string, unknown>);
  return entries.length > 0 ? entries : null;
}

function hasControlChar(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

/** Most nodes and deepest nesting the row's bounded writer visits in one value. */
const ROW_MAX_NODES = 1000;
const ROW_MAX_DEPTH = 64;

interface RowWriter {
  out: string;
  nodes: number;
  truncated: boolean;
  ancestors: Set<object>;
}

/** The writer has what the row can draw (or hit a limit): stop walking. */
function rowSpent(w: RowWriter): boolean {
  return w.truncated || w.out.length > TOOL_ARGS_VALUE_BUDGET;
}

/** A string as JSON, sliced first so a huge one is never quoted whole. */
function quoteBounded(text: string): string {
  return JSON.stringify(text.slice(0, TOOL_ARGS_VALUE_BUDGET + 1));
}

/**
 * Compact JSON of a nested value, written until it is longer than the value budget
 * (or a node / depth limit is hit), masking secret-looking keys as JSON.stringify's
 * replacer does. For a value that fits the budget the output is byte-identical to
 * `JSON.stringify` with a replacer that masks secret-looking keys. Throws on a BigInt or a cycle, like it.
 */
function writeRowJson(w: RowWriter, key: string, raw: unknown, depth: number): void {
  let value = raw;
  if (value !== null && typeof value === "object") {
    const toJSON = (value as { toJSON?: unknown }).toJSON;
    if (typeof toJSON === "function") value = toJSON.call(value, key);
  }
  if (typeof value === "bigint") throw new TypeError("bigint");
  if (value === null || typeof value !== "object") {
    if (typeof value === "string") w.out += quoteBounded(value);
    else w.out += JSON.stringify(value) ?? "null";
    return;
  }
  if (++w.nodes > ROW_MAX_NODES || depth > ROW_MAX_DEPTH) {
    w.truncated = true;
    return;
  }
  if (w.ancestors.has(value)) throw new TypeError("cycle");
  w.ancestors.add(value);
  if (Array.isArray(value)) {
    w.out += "[";
    for (let i = 0; i < value.length && !rowSpent(w); i++) {
      if (i > 0) w.out += ",";
      const item = value[i];
      if (item === undefined || typeof item === "function" || typeof item === "symbol") {
        w.out += "null";
      } else {
        writeRowJson(w, String(i), item, depth + 1);
      }
    }
    if (!rowSpent(w)) w.out += "]";
  } else {
    w.out += "{";
    let first = true;
    for (const k in value as Record<string, unknown>) {
      if (rowSpent(w)) break;
      if (Object.getOwnPropertyDescriptor(value, k) === undefined) continue;
      let item: unknown = (value as Record<string, unknown>)[k];
      if (isSecretArgKey(k)) item = TOOL_ARGS_MASK;
      if (item === undefined || typeof item === "function" || typeof item === "symbol") continue;
      if (!first) w.out += ",";
      first = false;
      w.out += `${quoteBounded(k)}:`;
      writeRowJson(w, k, item, depth + 1);
    }
    if (!rowSpent(w)) w.out += "}";
  }
  w.ancestors.delete(value);
}

/** One value as the row draws it, already cut to the per-value budget. */
function drawValue(key: string, value: unknown): string {
  if (isSecretArgKey(key)) return TOOL_ARGS_MASK;
  try {
    if (typeof value === "string") {
      // Only the first characters can be drawn, so only they decide bare vs quoted
      // (and a megabyte string is never quoted whole).
      const head = value.slice(0, TOOL_ARGS_VALUE_BUDGET + 1);
      const bare = head !== "" && !/[\s="]/.test(head) && !hasControlChar(head);
      return cut(bare ? head : JSON.stringify(head), TOOL_ARGS_VALUE_BUDGET);
    }
    if (value === undefined || typeof value === "function" || typeof value === "symbol") {
      return TOOL_ARGS_UNSERIALISABLE;
    }
    const w: RowWriter = { out: "", nodes: 0, truncated: false, ancestors: new Set() };
    writeRowJson(w, key, value, 0);
    return w.truncated
      ? `${w.out.slice(0, TOOL_ARGS_VALUE_BUDGET)}…`
      : cut(w.out, TOOL_ARGS_VALUE_BUDGET);
  } catch {
    return TOOL_ARGS_UNSERIALISABLE;
  }
}

/**
 * The one-line `key=value` form of a payload's `arguments`, in key order, or "" when
 * there is nothing to draw (empty, missing or not an object). Keys that no longer fit
 * the line budget are summarised with `moreArgumentsText` (`toolConfirmMoreText`). Walks the keys and stops
 * serialising once the budget is spent; never serialises the object whole.
 */
export function toolCallArgsOneLine(args: unknown): string {
  const entries = argEntries(args);
  if (!entries) return "";
  let line = "";
  let drawn = 0;
  for (const [key, value] of entries) {
    const piece = `${key}=${drawValue(key, value)}`;
    const next = drawn === 0 ? piece : `${line} ${piece}`;
    if (next.length > TOOL_ARGS_LINE_BUDGET) {
      if (drawn === 0) {
        line = cut(piece, TOOL_ARGS_LINE_BUDGET);
        drawn = 1;
      }
      break;
    }
    line = next;
    drawn += 1;
  }
  const left = entries.length - drawn;
  return left > 0 ? `${line} · ${moreArgumentsText(left)}` : line;
}

/** Most containers and deepest nesting the block's bounded writer visits. */
const BLOCK_MAX_NODES = 5000;
const BLOCK_MAX_DEPTH = 64;

interface BlockWriter {
  out: string;
  nodes: number;
  truncated: boolean;
  ancestors: Set<object>;
}

function blockSpent(w: BlockWriter): boolean {
  return w.truncated || w.out.length > TOOL_ARGS_BLOCK_BUDGET;
}

function quoteBlock(text: string): string {
  return JSON.stringify(text.slice(0, TOOL_ARGS_BLOCK_BUDGET + 1));
}

function indentOf(depth: number): string {
  return "  ".repeat(depth);
}

/**
 * 2-space pretty JSON of a value, written until it is longer than the block budget (or
 * a node / depth limit is hit), masking secret-looking keys at any depth. For a value
 * that fits, the output is byte-identical to `JSON.stringify` (2-space) with the same masking replacer.
 * Throws on a BigInt, a cycle or a throwing getter / `toJSON`.
 */
function writeBlockJson(w: BlockWriter, key: string, raw: unknown, depth: number): void {
  let value = raw;
  if (value !== null && typeof value === "object") {
    const toJSON = (value as { toJSON?: unknown }).toJSON;
    if (typeof toJSON === "function") value = toJSON.call(value, key);
  }
  if (typeof value === "bigint") throw new TypeError("bigint");
  if (value === null || typeof value !== "object") {
    if (typeof value === "string") w.out += quoteBlock(value);
    else w.out += JSON.stringify(value) ?? "null";
    return;
  }
  if (++w.nodes > BLOCK_MAX_NODES || depth > BLOCK_MAX_DEPTH) {
    w.truncated = true;
    return;
  }
  if (w.ancestors.has(value)) throw new TypeError("cycle");
  w.ancestors.add(value);
  const inner = indentOf(depth + 1);
  if (Array.isArray(value)) {
    w.out += "[";
    for (let i = 0; i < value.length && !blockSpent(w); i++) {
      w.out += `${i > 0 ? "," : ""}\n${inner}`;
      const item = value[i];
      if (item === undefined || typeof item === "function" || typeof item === "symbol") {
        w.out += "null";
      } else {
        writeBlockJson(w, String(i), item, depth + 1);
      }
    }
    if (!blockSpent(w)) w.out += value.length > 0 ? `\n${indentOf(depth)}]` : "]";
  } else {
    w.out += "{";
    let first = true;
    for (const k in value as Record<string, unknown>) {
      if (blockSpent(w)) break;
      if (Object.getOwnPropertyDescriptor(value, k) === undefined) continue;
      let item: unknown = (value as Record<string, unknown>)[k];
      if (isSecretArgKey(k)) item = TOOL_ARGS_MASK;
      if (item === undefined || typeof item === "function" || typeof item === "symbol") continue;
      w.out += `${first ? "" : ","}\n${inner}${quoteBlock(k)}: `;
      first = false;
      writeBlockJson(w, k, item, depth + 1);
    }
    if (!blockSpent(w)) w.out += first ? "}" : `\n${indentOf(depth)}}`;
  }
  w.ancestors.delete(value);
}

/**
 * The full arguments as 2-space pretty JSON (secret-looking values masked), capped at
 * `TOOL_ARGS_BLOCK_BUDGET` characters, or null when there is nothing to draw. Walks the
 * structure and stops once the cap is spent (a deep or huge value is cut with `…`); a
 * key whose value cannot be serialised draws as `[unserialisable]` without losing the
 * others.
 */
export function toolCallArgsBlock(args: unknown): string | null {
  const entries = argEntries(args);
  if (!entries) return null;
  const w: BlockWriter = { out: "{", nodes: 0, truncated: false, ancestors: new Set() };
  let first = true;
  for (const [key, value] of entries) {
    if (blockSpent(w)) break;
    const item = isSecretArgKey(key) ? TOOL_ARGS_MASK : value;
    if (item === undefined || typeof item === "function" || typeof item === "symbol") continue;
    w.out += `${first ? "" : ","}\n  ${quoteBlock(key)}: `;
    first = false;
    const mark = w.out.length;
    try {
      writeBlockJson(w, key, item, 1);
    } catch {
      w.out = `${w.out.slice(0, mark)}${JSON.stringify(TOOL_ARGS_UNSERIALISABLE)}`;
      w.ancestors.clear();
    }
  }
  if (!blockSpent(w)) w.out += first ? "}" : "\n}";
  return blockSpent(w) ? `${w.out.slice(0, TOOL_ARGS_BLOCK_BUDGET)}…` : w.out;
}

/** The "no card" note for an `ask_skipped` value; only the three known values have one. */
function askSkippedText(value: unknown): string | undefined {
  switch (value) {
    case "user":
      return "no card (your grant)";
    case "tool":
      return "no card (tool setting)";
    case "workspace":
      return "no card (workspace)";
    default:
      return undefined;
  }
}

/**
 * The Detailed view line for a `tool_called` trace row: `Called: tool · k=v …`, then
 * `· write` for a mutating call and `· no card (…)` when the ask-before-running card
 * was skipped. The suffix is never cut by the arguments budget. A call with no
 * arguments reads exactly `Called: tool`.
 */
export function describeToolCalled(payload: Partial<ToolCalledPayload> | null | undefined): string {
  let text = `Called: ${payload?.tool ?? "a tool"}`;
  const line = toolCallArgsOneLine(payload?.arguments);
  if (line) text += ` · ${line}`;
  if (payload?.mutating === true) text += " · write";
  const skipped = askSkippedText(payload?.ask_skipped);
  if (skipped) text += ` · ${skipped}`;
  return text;
}

/** The arguments' expandable block for a trace event, or null when it has none. */
export function traceEventArgumentsBlock(eventType: string, payload: unknown): string | null {
  if (eventType !== "tool_called" && eventType !== "tool_confirm") return null;
  const args = (payload as Partial<ToolCalledPayload | ToolConfirmPayload> | null | undefined)
    ?.arguments;
  return toolCallArgsBlock(args);
}

/**
 * Whether a trace row has arguments to disclose: a `tool_called` / `tool_confirm`
 * payload whose `arguments` is a plain object with a key. A cheap check (reads no
 * value) so a panel can decide to draw the disclosure without building the block.
 */
export function hasToolCallArgs(eventType: string, payload: unknown): boolean {
  if (eventType !== "tool_called" && eventType !== "tool_confirm") return false;
  const args = (payload as { arguments?: unknown } | null | undefined)?.arguments;
  if (args === null || typeof args !== "object" || Array.isArray(args)) return false;
  for (const _ in args) return true;
  return false;
}
