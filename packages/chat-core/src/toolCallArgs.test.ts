import { describe, expect, it } from "vitest";
import {
  describeToolCalled,
  hasToolCallArgs,
  isSecretArgKey,
  TOOL_ARGS_BLOCK_BUDGET,
  toolCallArgsBlock,
  toolCallArgsOneLine,
  traceEventArgumentsBlock,
} from "./toolCallArgs";
import { describeToolConfirm } from "./toolConfirm";

describe("toolCallArgsOneLine", () => {
  it("draws nothing for empty, missing and non-object arguments", () => {
    expect(toolCallArgsOneLine({})).toBe("");
    expect(toolCallArgsOneLine(undefined)).toBe("");
    expect(toolCallArgsOneLine(null)).toBe("");
    expect(toolCallArgsOneLine("oops")).toBe("");
    expect(toolCallArgsOneLine(["a"])).toBe("");
    expect(toolCallArgsOneLine(42)).toBe("");
  });

  it("draws key=value pairs in key order, numbers booleans and null bare", () => {
    expect(
      toolCallArgsOneLine({ url: "https://x.io/a", max_chars: 2000, force: false, v: null })
    ).toBe("url=https://x.io/a max_chars=2000 force=false v=null");
  });

  it("quotes a string that is empty or holds whitespace, =, a quote or a control character", () => {
    expect(toolCallArgsOneLine({ a: "" })).toBe('a=""');
    expect(toolCallArgsOneLine({ a: "two words" })).toBe('a="two words"');
    expect(toolCallArgsOneLine({ a: "x=y" })).toBe('a="x=y"');
    expect(toolCallArgsOneLine({ a: 'say "hi"' })).toBe('a="say \\"hi\\""');
    expect(toolCallArgsOneLine({ a: "line\nbreak" })).toBe('a="line\\nbreak"');
    expect(toolCallArgsOneLine({ a: "tab\there" })).toBe('a="tab\\there"');
    expect(toolCallArgsOneLine({ a: "bell\u0007" })).toBe('a="bell\\u0007"');
  });

  it("draws nested objects and arrays as compact JSON", () => {
    expect(toolCallArgsOneLine({ f: { a: [1, 2], b: "x" }, l: [1, "b"] })).toBe(
      'f={"a":[1,2],"b":"x"} l=[1,"b"]'
    );
  });

  it("cuts a value over 60 characters with an ellipsis", () => {
    const line = toolCallArgsOneLine({ q: "a".repeat(500) });
    expect(line).toBe(`q=${"a".repeat(60)}…`);
    expect(toolCallArgsOneLine({ q: "a".repeat(60) })).toBe(`q=${"a".repeat(60)}`);
  });

  it("leaves out keys past 120 characters and says how many", () => {
    const args = { a: "x".repeat(50), b: "y".repeat(50), c: "z".repeat(50), d: 1, e: 2 };
    const line = toolCallArgsOneLine(args);
    expect(line).toBe(
      `${`a=${"x".repeat(50)}`} ${`b=${"y".repeat(50)}`} · 3 more arguments not shown`
    );
    expect(
      toolCallArgsOneLine({ a: "x".repeat(50), b: "y".repeat(50), c: "z".repeat(20) })
    ).toContain("· 1 more argument not shown");
  });

  it("cuts a single over-long key to the line budget", () => {
    const line = toolCallArgsOneLine({ [`k${"x".repeat(300)}`]: 1, b: 2 });
    expect(line.startsWith(`k${"x".repeat(100)}`)).toBe(true);
    expect(line).toContain("… · 1 more argument not shown");
  });

  it("draws a value that cannot be serialised as [unserialisable]", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    expect(toolCallArgsOneLine({ a: 1n, b: circular, c: () => 1, d: 2 })).toBe(
      "a=[unserialisable] b=[unserialisable] c=[unserialisable] d=2"
    );
  });

  it("masks by key name, at any depth, and not a lookalike", () => {
    expect(isSecretArgKey("access_token")).toBe(true);
    expect(isSecretArgKey("X-Api-Key")).toBe(true);
    expect(isSecretArgKey("client_secret")).toBe(true);
    expect(isSecretArgKey("Authorization")).toBe(true);
    expect(isSecretArgKey("max_tokens")).toBe(false);
    expect(
      toolCallArgsOneLine({
        access_token: "abc",
        "X-Api-Key": "k",
        client_secret: { a: 1 },
        max_tokens: 5,
        headers: { Authorization: "Bearer zzz", ok: "y" },
      })
    ).toBe(
      'access_token=•••• X-Api-Key=•••• client_secret=•••• max_tokens=5 headers={"Authorization":"••••","ok":"y"}'
    );
  });
});

describe("toolCallArgsBlock", () => {
  it("is null when there is nothing to draw", () => {
    expect(toolCallArgsBlock({})).toBeNull();
    expect(toolCallArgsBlock(undefined)).toBeNull();
    expect(toolCallArgsBlock("x")).toBeNull();
  });

  it("pretty-prints with two spaces and masks secrets", () => {
    expect(toolCallArgsBlock({ url: "u", nested: { api_key: "k", n: 1 } })).toBe(
      '{\n  "url": "u",\n  "nested": {\n    "api_key": "••••",\n    "n": 1\n  }\n}'
    );
  });

  it("caps a huge value", () => {
    const text = toolCallArgsBlock({ blob: "a".repeat(2_000_000) }) ?? "";
    expect(text.length).toBeLessThanOrEqual(TOOL_ARGS_BLOCK_BUDGET + 1);
    expect(text.endsWith("…")).toBe(true);
  });

  it("keeps the serialisable keys when one cannot be serialised", () => {
    expect(toolCallArgsBlock({ a: 1n, b: 2, token: "t" })).toBe(
      '{\n  "a": "[unserialisable]",\n  "b": 2,\n  "token": "••••"\n}'
    );
  });
});

describe("describeToolCalled", () => {
  it("reads exactly Called: tool with no arguments", () => {
    expect(describeToolCalled({ tool: "fetch_page", arguments: {} })).toBe("Called: fetch_page");
    expect(describeToolCalled({ tool: "fetch_page" })).toBe("Called: fetch_page");
  });

  it("falls back to today's label on a malformed payload without throwing", () => {
    expect(describeToolCalled({ tool: "t", arguments: "nope" as never })).toBe("Called: t");
    expect(describeToolCalled({ tool: "t", arguments: null as never })).toBe("Called: t");
    expect(describeToolCalled(undefined)).toBe("Called: a tool");
  });

  it("adds the arguments, then the write and no-card suffixes", () => {
    expect(
      describeToolCalled({
        tool: "fetch_page",
        arguments: { url: "https://x.io" },
        mutating: true,
        ask_skipped: "workspace",
      })
    ).toBe("Called: fetch_page · url=https://x.io · write · no card (workspace)");
    expect(
      describeToolCalled({ tool: "t", arguments: {}, mutating: false, ask_skipped: "user" })
    ).toBe("Called: t · no card (your grant)");
    expect(describeToolCalled({ tool: "t", arguments: {}, ask_skipped: "tool" })).toBe(
      "Called: t · no card (tool setting)"
    );
  });

  it("never cuts the suffix away with the arguments budget", () => {
    const text = describeToolCalled({
      tool: "t",
      arguments: { a: "x".repeat(500), b: "y".repeat(500) },
      mutating: true,
      ask_skipped: "tool",
    });
    expect(text.endsWith(" · write · no card (tool setting)")).toBe(true);
  });
});

describe("describeToolConfirm arguments", () => {
  it("adds the redacted arguments after the outcome", () => {
    expect(
      describeToolConfirm({
        tool: "transfer",
        outcome: "approved",
        arguments: { amount: 5, to: "bob" },
      } as never)
    ).toBe("Tool approved: transfer · amount=5 to=bob");
  });

  it("is unchanged with no or malformed arguments", () => {
    expect(
      describeToolConfirm({ tool: "transfer", outcome: "declined", arguments: {} } as never)
    ).toBe("Tool declined: transfer");
    expect(
      describeToolConfirm({ tool: "transfer", outcome: "declined", arguments: 3 } as never)
    ).toBe("Tool declined: transfer");
  });
});

describe("traceEventArgumentsBlock", () => {
  it("answers for tool_called and tool_confirm only", () => {
    const payload = { tool: "t", arguments: { a: 1 } };
    expect(traceEventArgumentsBlock("tool_called", payload)).toBe('{\n  "a": 1\n}');
    expect(traceEventArgumentsBlock("tool_confirm", payload)).toBe('{\n  "a": 1\n}');
    expect(traceEventArgumentsBlock("tool_call_deduplicated", payload)).toBeNull();
    expect(traceEventArgumentsBlock("tool_called", null)).toBeNull();
  });
});

describe("hasToolCallArgs", () => {
  it("is true only for a tool_called / tool_confirm row with a non-empty plain object", () => {
    expect(hasToolCallArgs("tool_called", { arguments: { a: 1 } })).toBe(true);
    expect(hasToolCallArgs("tool_confirm", { arguments: { a: 1 } })).toBe(true);
    expect(hasToolCallArgs("tool_called", { arguments: {} })).toBe(false);
    expect(hasToolCallArgs("tool_called", { arguments: [1] })).toBe(false);
    expect(hasToolCallArgs("tool_called", { arguments: "x" })).toBe(false);
    expect(hasToolCallArgs("tool_called", null)).toBe(false);
    expect(hasToolCallArgs("tool_result", { arguments: { a: 1 } })).toBe(false);
  });

  it("reads no argument value", () => {
    let reads = 0;
    const args = new Proxy(
      { a: 1, b: 2 },
      {
        get: (t, k) => {
          reads++;
          return Reflect.get(t, k);
        },
      }
    );
    expect(hasToolCallArgs("tool_called", { arguments: args })).toBe(true);
    expect(reads).toBe(0);
  });
});

const EQUIVALENCE_VALUES: unknown[] = [
  [],
  {},
  [1, "a", null, true, [2, { b: 3 }]],
  { a: undefined, b: () => 1, c: 2, d: [undefined, () => 1, Symbol("s")] },
  { n: NaN, i: Infinity, when: new Date(0) },
  { 'q"k': "v\n", ünï: "x" },
  { token: "t", nested: { password: undefined, ok: 1 } },
  { a: [], b: {}, c: [[], [{}]], d: { e: { f: [1, 2, { g: null }] } } },
];
const mask = (k: string, v: unknown) => (k !== "" && /token|password/.test(k) ? "••••" : v);

describe("the row's bounded writer for nested values", () => {
  it("matches JSON.stringify for values that fit the budget", () => {
    const values: unknown[] = [
      [],
      {},
      [1, "a", null, true, [2, { b: 3 }]],
      { a: undefined, b: () => 1, c: 2, d: [undefined, () => 1, Symbol("s")] },
      { n: NaN, i: Infinity, when: new Date(0) },
      { 'q"k': "v\n", ünï: "x" },
      { token: "t", nested: { password: undefined, ok: 1 } },
    ];
    const mask = (k: string, v: unknown) => (k !== "" && /token|password/.test(k) ? "••••" : v);
    for (const value of values) {
      expect(toolCallArgsOneLine({ v: value })).toBe(`v=${JSON.stringify(value, mask)}`);
    }
  });

  it("stops walking a huge array once the budget is spent", () => {
    let reads = 0;
    const big = new Proxy(
      Array.from({ length: 100_000 }, (_, i) => `item-${i}`),
      {
        get: (t, k, r) => {
          reads++;
          return Reflect.get(t, k, r);
        },
      }
    );
    const line = toolCallArgsOneLine({ files: big });
    expect(line.length).toBeLessThanOrEqual("files=".length + 61);
    expect(line.endsWith("…")).toBe(true);
    expect(reads).toBeLessThan(100);
  });

  it("stops on a huge object, a very wide array of empties and very deep nesting", () => {
    let reads = 0;
    const wide: Record<string, number> = {};
    for (let i = 0; i < 50_000; i++) wide[`k${i}`] = i;
    const proxied = new Proxy(wide, {
      get: (t, k) => {
        reads++;
        return Reflect.get(t, k);
      },
    });
    expect(toolCallArgsOneLine({ v: proxied }).length).toBeLessThanOrEqual(2 + 61);
    expect(reads).toBeLessThan(100);

    const empties = toolCallArgsOneLine({ v: Array.from({ length: 100_000 }, () => []) });
    expect(empties.length).toBeLessThanOrEqual(2 + 61);

    let deep: unknown = 1;
    for (let i = 0; i < 5000; i++) deep = [deep];
    const deepLine = toolCallArgsOneLine({ v: deep });
    expect(deepLine.length).toBeLessThanOrEqual(2 + 61);
  });

  it("slices a huge string inside a nested value before quoting it", () => {
    const line = toolCallArgsOneLine({ v: { text: "z".repeat(3_000_000) } });
    expect(line).toBe(`v={"text":"${"z".repeat(60 - 9)}…`);
  });

  it("still draws a cycle as [unserialisable]", () => {
    const c: Record<string, unknown> = {};
    c.self = c;
    expect(toolCallArgsOneLine({ v: c })).toBe("v=[unserialisable]");
  });
});

describe("the block's bounded writer", () => {
  it("matches JSON.stringify(args, replacer, 2) for values that fit the cap", () => {
    for (const value of EQUIVALENCE_VALUES) {
      const args = { v: value, w: "s", token: "t" };
      expect(toolCallArgsBlock(args)).toBe(JSON.stringify(args, mask, 2));
    }
    expect(toolCallArgsBlock({ a: undefined, b: 1 })).toBe(
      JSON.stringify({ a: undefined, b: 1 }, mask, 2)
    );
  });

  it("stops walking a 5M-element array once the cap is spent", () => {
    let reads = 0;
    const big = new Proxy(
      Array.from({ length: 5_000_000 }, () => 1),
      {
        get: (t, k, r) => {
          reads++;
          return Reflect.get(t, k, r);
        },
      }
    );
    const text = toolCallArgsBlock({ w: big }) ?? "";
    expect(text.length).toBeLessThanOrEqual(TOOL_ARGS_BLOCK_BUDGET + 1);
    expect(text.endsWith("…")).toBe(true);
    expect(reads).toBeLessThan(20_000);
  });

  it("cuts a very deep value with an ellipsis instead of losing the key", () => {
    let deep: unknown = 1;
    for (let i = 0; i < 100_000; i++) deep = [deep];
    const text = toolCallArgsBlock({ d: deep, ok: 1 }) ?? "";
    expect(text).not.toContain("[unserialisable]");
    expect(text.endsWith("…")).toBe(true);
    expect(text.startsWith('{\n  "d": [\n    [')).toBe(true);
  });

  it("draws a cycle, a BigInt or a throwing getter for that key only", () => {
    const cyc: Record<string, unknown> = {};
    cyc.self = cyc;
    const getter = {
      get boom(): number {
        throw new Error("no");
      },
    };
    const text = toolCallArgsBlock({ a: cyc, b: 1n, c: getter, d: "kept" });
    expect(text).toBe(
      '{\n  "a": "[unserialisable]",\n  "b": "[unserialisable]",\n  "c": "[unserialisable]",\n  "d": "kept"\n}'
    );
  });
});

describe("ask_skipped only speaks for its three values", () => {
  it("adds nothing for an inherited object key", () => {
    for (const bad of ["toString", "constructor", "__proto__", "hasOwnProperty", ""]) {
      expect(describeToolCalled({ tool: "t", arguments: {}, ask_skipped: bad as never })).toBe(
        "Called: t"
      );
    }
  });
});
