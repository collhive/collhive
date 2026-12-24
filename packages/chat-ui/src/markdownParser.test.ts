import { isPathologicalMarkdown, type MdDocument, parseMarkdown } from "@collhive/chat-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Counts the pre-check calls made by the parser module itself (parseMarkdown
// calls its own binding inside chat-core, which this wrapper does not see).
vi.mock("@collhive/chat-core", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@collhive/chat-core")>();
  return { ...actual, isPathologicalMarkdown: vi.fn(actual.isPathologicalMarkdown) };
});

import {
  createMarkdownParser,
  MARKDOWN_SYNC_LIMIT_CHARS,
  MARKDOWN_SYNC_LIMIT_LINES,
  MARKDOWN_WORKER_MAX_RESTARTS,
  MARKDOWN_WORKER_STARTUP_TIMEOUT_MS,
  MARKDOWN_WORKER_TIMEOUT_MS,
  type MarkdownWorkerRequest,
  type WorkerLike,
} from "./markdownParser";

class FakeWorker implements WorkerLike {
  static all: FakeWorker[] = [];
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  sent: MarkdownWorkerRequest[] = [];
  terminated = false;
  constructor() {
    FakeWorker.all.push(this);
  }
  postMessage(message: unknown) {
    this.sent.push(message as MarkdownWorkerRequest);
  }
  terminate() {
    this.terminated = true;
  }
  /** The module finished loading (the real worker posts this once). */
  ready() {
    this.onmessage?.({ data: { ready: true } });
  }
  reply(index: number, doc: MdDocument | null) {
    this.onmessage?.({ data: { id: this.sent[index].id, doc } });
  }
}

const doc = (text: string): MdDocument => ({
  blocks: [{ type: "paragraph", children: [{ type: "text", value: text }] }],
});
const big = (tag: string) => `${tag} ${"word ".repeat(MARKDOWN_SYNC_LIMIT_CHARS / 4)}`;

beforeEach(() => {
  FakeWorker.all = [];
  vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

describe("createMarkdownParser", () => {
  it("parses a small text on the UI thread, with no worker at all", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const sync = parser.parseSync?.("# Hi", { streaming: false });
    expect(sync?.blocks[0]).toMatchObject({ type: "heading" });
    expect(FakeWorker.all).toHaveLength(0);
  });

  it("sends a big text to the worker and resolves with its reply", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const text = big("a");
    expect(parser.parseSync?.(text, { streaming: false })).toBeUndefined();
    const p = parser.parse(text, { streaming: false });
    expect(FakeWorker.all).toHaveLength(1);
    FakeWorker.all[0].reply(0, doc("parsed"));
    await expect(p).resolves.toEqual(doc("parsed"));
  });

  it("caches a finished answer's result: the second ask is answered at once, with no message", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const text = big("cached");
    const first = parser.parse(text, { streaming: false });
    FakeWorker.all[0].reply(0, doc("x"));
    await first;
    expect(parser.parseSync?.(text, { streaming: false })).toEqual(doc("x"));
    expect(FakeWorker.all[0].sent).toHaveLength(1);
  });

  it("sends one request at a time and replaces a caller's older queued request (latest wins)", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const t1 = big("one");
    const t2 = big("two");
    const t3 = big("three");
    const p1 = parser.parse(t1, { streaming: true, key: "bubble" });
    const p2 = parser.parse(t2, { streaming: true, key: "bubble" });
    const p3 = parser.parse(t3, { streaming: true, key: "bubble" });
    const w = FakeWorker.all[0];
    expect(w.sent.map((m) => m.text)).toEqual([t1]); // only one in flight
    await expect(p2).resolves.toBeNull(); // superseded while queued
    w.reply(0, doc("one"));
    await p1;
    expect(w.sent.map((m) => m.text)).toEqual([t1, t3]); // the middle one never went
    w.reply(1, doc("three"));
    await expect(p3).resolves.toEqual(doc("three"));
  });

  it("different bubbles' requests both go, in order", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const a = parser.parse(big("a"), { streaming: false, key: "A" });
    const b = parser.parse(big("b"), { streaming: false, key: "B" });
    const w = FakeWorker.all[0];
    w.reply(0, doc("a"));
    await a;
    expect(w.sent).toHaveLength(2);
    w.reply(1, doc("b"));
    await expect(b).resolves.toEqual(doc("b"));
  });

  it("a parse that does not answer in time: worker killed, fresh worker, the text plain and remembered", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const slow = big("slow");
    const p = parser.parse(slow, { streaming: false });
    FakeWorker.all[0].ready();
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS + 1);
    await expect(p).resolves.toBeNull();
    expect(FakeWorker.all[0].terminated).toBe(true);
    // Remembered: asking again is answered plain at once, no new message anywhere.
    expect(parser.parseSync?.(slow, { streaming: false })).toBeNull();
    // The next request starts a FRESH worker and works.
    const next = parser.parse(big("next"), { streaming: false });
    expect(FakeWorker.all).toHaveLength(2);
    FakeWorker.all[1].reply(0, doc("ok"));
    await expect(next).resolves.toEqual(doc("ok"));
  });

  it("text that grows from a too-slow streaming text stays plain; a finished text gets one attempt", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const slow = big("slow");
    const p = parser.parse(slow, { streaming: true, key: "k" });
    FakeWorker.all[0].ready();
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS + 1);
    await p;
    expect(parser.parseSync?.(`${slow} and more`, { streaming: true })).toBeNull();
    // The stream ends: the finished text is not the remembered one, so it gets an attempt.
    expect(parser.parseSync?.(`${slow} and more`, { streaming: false })).toBeUndefined();
  });

  it("requests queued behind a timed-out one still run, on the fresh worker", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const slow = parser.parse(big("slow"), { streaming: false, key: "A" });
    const waiting = parser.parse(big("waiting"), { streaming: false, key: "B" });
    FakeWorker.all[0].ready();
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS + 1);
    await slow;
    expect(FakeWorker.all).toHaveLength(2);
    FakeWorker.all[1].reply(0, doc("w"));
    await expect(waiting).resolves.toEqual(doc("w"));
  });

  it("unsafe text under the sync limit is refused on the spot; above it the worker refuses it", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const small = "*".repeat(MARKDOWN_SYNC_LIMIT_CHARS - 10);
    expect(parser.parseSync?.(small, { streaming: false })).toBeNull();
    expect(FakeWorker.all).toHaveLength(0);

    const large = "*".repeat(10_000);
    expect(parser.parseSync?.(large, { streaming: false })).toBeUndefined();
    const p = parser.parse(large, { streaming: false });
    expect(FakeWorker.all).toHaveLength(1);
    // The real worker answers with parseMarkdown, which refuses the same text.
    FakeWorker.all[0].reply(0, parseMarkdown(large, { streaming: false }));
    await expect(p).resolves.toBeNull();
  });

  it("a large streaming text is not scanned by the pre-check on the UI thread", () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const spy = vi.mocked(isPathologicalMarkdown);
    spy.mockClear();
    const text = "```\na\n```\n".repeat(20_000);
    expect(parser.parseSync?.(text, { streaming: true })).toBeUndefined();
    void parser.parse(text, { streaming: true });
    expect(spy).not.toHaveBeenCalled();
  });

  it("a 200 KB text of tiny fences costs the UI thread next to nothing per frame", () => {
    vi.useRealTimers(); // fake timers freeze performance.now(); the restore is in afterEach
    const parser = createMarkdownParser(() => new FakeWorker());
    const text = "```\na\n```\n".repeat(19_990); // just under the size limit, so each frame is scanned in full
    const times: number[] = [];
    for (let i = 0; i < 9; i++) {
      const t = performance.now();
      parser.parseSync?.(`${text}${i}`, { streaming: true });
      times.push(performance.now() - t);
    }
    times.sort((a, b) => a - b);
    expect(times[4]).toBeLessThan(5);
  });

  it("without a Worker: small texts parse, large ones stay plain, nothing blocks", async () => {
    const parser = createMarkdownParser(null);
    expect(parser.parseSync?.("**a**", { streaming: false })).not.toBeNull();
    expect(parser.parseSync?.(big("large"), { streaming: false })).toBeNull();
    await expect(parser.parse(big("large"), { streaming: false })).resolves.toBeNull();
  });

  it("a worker that fails to load turns every waiting and later large text plain", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const p = parser.parse(big("a"), { streaming: false });
    for (let i = 0; i <= MARKDOWN_WORKER_MAX_RESTARTS; i++) FakeWorker.all[i].onerror?.({});
    await expect(p).resolves.toBeNull();
    expect(parser.parseSync?.(big("b"), { streaming: false })).toBeNull();
  });

  it("a worker that cannot be constructed is the same", async () => {
    const parser = createMarkdownParser(() => {
      throw new Error("no worker here");
    });
    await expect(parser.parse(big("a"), { streaming: false })).resolves.toBeNull();
  });

  it("a text with many short lines goes to the worker even when it is small", () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const lines = Array.from({ length: MARKDOWN_SYNC_LIMIT_LINES + 1 }, () => "- a").join("\n");
    expect(lines.length).toBeLessThan(MARKDOWN_SYNC_LIMIT_CHARS);
    expect(parser.parseSync?.(lines, { streaming: false })).toBeUndefined();
  });

  it("the parse timeout starts when the worker is ready, not at start-up", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const p = parser.parse(big("late"), { streaming: false });
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS * 3); // slow start-up: no parse timeout yet
    expect(FakeWorker.all[0].terminated).toBe(false);
    FakeWorker.all[0].ready();
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS - 1);
    expect(FakeWorker.all[0].terminated).toBe(false);
    FakeWorker.all[0].reply(0, doc("late"));
    await expect(p).resolves.toEqual(doc("late"));
  });

  it("a worker that never starts is an error (restarted), not a too-slow text", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const text = big("nostart");
    const p = parser.parse(text, { streaming: false });
    vi.advanceTimersByTime(MARKDOWN_WORKER_STARTUP_TIMEOUT_MS + 1);
    expect(FakeWorker.all[0].terminated).toBe(true);
    expect(FakeWorker.all).toHaveLength(2); // a fresh worker got the same request
    expect(FakeWorker.all[1].sent.map((m) => m.text)).toEqual([text]);
    FakeWorker.all[1].ready();
    FakeWorker.all[1].reply(0, doc("ok"));
    await expect(p).resolves.toEqual(doc("ok"));
    expect(parser.parseSync?.(text, { streaming: false })).toEqual(doc("ok")); // not remembered as too slow
  });

  it("restarts a worker that errors a few times before giving up for the session", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const p = parser.parse(big("err"), { streaming: false });
    // (never ready: the request is replayed on each fresh worker)
    for (let i = 0; i < MARKDOWN_WORKER_MAX_RESTARTS; i++) {
      FakeWorker.all[i].onerror?.({});
      expect(FakeWorker.all).toHaveLength(i + 2); // replaced, request re-sent
    }
    FakeWorker.all[MARKDOWN_WORKER_MAX_RESTARTS].onerror?.({}); // one too many
    await expect(p).resolves.toBeNull();
    expect(parser.parseSync?.(big("after"), { streaming: false })).toBeNull();
  });

  it("an error followed by a good worker keeps the session working", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const p = parser.parse(big("one"), { streaming: false });
    FakeWorker.all[0].onerror?.({});
    FakeWorker.all[1].ready();
    FakeWorker.all[1].reply(0, doc("one"));
    await expect(p).resolves.toEqual(doc("one"));
    const q = parser.parse(big("two"), { streaming: false });
    FakeWorker.all[1].reply(1, doc("two"));
    await expect(q).resolves.toEqual(doc("two"));
  });

  it("cancel drops a bubble's queued request but not the running one", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const running = parser.parse(big("run"), { streaming: false, key: "A" });
    const queued = parser.parse(big("queued"), { streaming: false, key: "B" });
    parser.cancel?.("B");
    await expect(queued).resolves.toBeNull();
    FakeWorker.all[0].reply(0, doc("run"));
    await expect(running).resolves.toEqual(doc("run"));
    expect(FakeWorker.all[0].sent).toHaveLength(1);
  });

  it("n3: a worker that dies after it was ready does not replay the request that was running", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const text = big("crasher");
    const p = parser.parse(text, { streaming: false });
    FakeWorker.all[0].ready();
    FakeWorker.all[0].onerror?.({});
    await expect(p).resolves.toBeNull();
    expect(FakeWorker.all.every((w) => w.sent.filter((m) => m.text === text).length <= 1)).toBe(
      true
    );
    expect(parser.parseSync?.(text, { streaming: false })).toBeNull(); // remembered
  });

  it("n4: a successful reply resets the restart count", async () => {
    const parser = createMarkdownParser(() => new FakeWorker());
    const last = () => FakeWorker.all[FakeWorker.all.length - 1];
    // Two start failures (replayed), then a good reply: the count is back to 0.
    const a = parser.parse(big("a"), { streaming: false });
    last().onerror?.({});
    last().onerror?.({});
    last().ready();
    last().reply(0, doc("a"));
    await expect(a).resolves.toEqual(doc("a"));
    // A slow text kills that worker (not an error), so the next one starts fresh...
    const slow = parser.parse(big("slow"), { streaming: false });
    vi.advanceTimersByTime(MARKDOWN_WORKER_TIMEOUT_MS + 1);
    await slow;
    // ...and survives MAX_RESTARTS more start failures: without the reset (2 + 3 > 3) it would give up.
    const b = parser.parse(big("b"), { streaming: false });
    for (let i = 0; i < MARKDOWN_WORKER_MAX_RESTARTS; i++) last().onerror?.({});
    last().ready();
    last().reply(0, doc("b"));
    await expect(b).resolves.toEqual(doc("b"));
  });
});
