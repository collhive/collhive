import { MAX_MARKDOWN_CHARS, type MdDocument, parseMarkdown } from "@collhive/chat-core";

// Where an answer's Markdown is parsed. micromark cannot
// be interrupted and a few inputs make it take seconds, so anything beyond a
// small text is parsed in a Web Worker the UI thread never waits for; a parse
// that does not answer in time is killed, and that text stays plain.

/** A parse the worker has not answered within this long is killed; its text stays plain. */
export const MARKDOWN_WORKER_TIMEOUT_MS = 2000;
/** The worker's own start-up (loading its module) gets this long, apart from any parse's timeout. */
export const MARKDOWN_WORKER_STARTUP_TIMEOUT_MS = 10_000;
/** A worker that errors or fails to start is replaced this many times before the session gives up on it. */
export const MARKDOWN_WORKER_MAX_RESTARTS = 3;
/** Texts up to this long are parsed on the UI thread (the pre-checks bound them to a few ms)... */
export const MARKDOWN_SYNC_LIMIT_CHARS = 2048;
/** ...and with at most this many lines: many tiny lines cost micromark more than their length says. */
export const MARKDOWN_SYNC_LIMIT_LINES = 150;
/** "Too slow" texts remembered, so they are not retried on every render. */
const TOO_SLOW_MAX = 50;
const RESULT_CACHE_MAX_ENTRIES = 16;
const RESULT_CACHE_MAX_CHARS = 200_000;

export interface MarkdownParseOptions {
  /** The text is a streaming answer (it will be sent again, longer, on the next frame). */
  streaming: boolean;
  /** One caller (one bubble): a newer request supersedes this caller's queued one. */
  key?: string;
}

export interface MarkdownParser {
  /**
   * The result now, when it is cheap or known: a small text, a cached one, one
   * the pre-checks refuse (`null`, shown plain; only a small text is checked here). `undefined` means "ask `parse`".
   */
  parseSync?(text: string, options: MarkdownParseOptions): MdDocument | null | undefined;
  /** The parsed tree, or `null` (show the text plain). Never rejects, never blocks. */
  parse(text: string, options: MarkdownParseOptions): Promise<MdDocument | null>;
  /** Drops this caller's queued request (its bubble went away). A request already running finishes. */
  cancel?(key: string): void;
}

/** The slice of the Worker API the client uses (so a test can fake it). */
export interface WorkerLike {
  postMessage(message: unknown): void;
  terminate(): void;
  onmessage: ((event: { data: unknown }) => void) | null;
  onerror: ((event: unknown) => void) | null;
}

export interface MarkdownWorkerRequest {
  id: number;
  text: string;
  streaming: boolean;
}
export interface MarkdownWorkerReply {
  id: number;
  doc: MdDocument | null;
}
/** Posted once by the worker when its module has loaded: parse timeouts count from here. */
export interface MarkdownWorkerReady {
  ready: true;
}

interface Pending {
  id: number;
  text: string;
  options: MarkdownParseOptions;
  resolve: (doc: MdDocument | null) => void;
}

/**
 * One long-lived worker shared by every bubble. Requests go one at a time (so
 * a timeout measures one parse, not the queue behind it); a bubble's newer
 * queued request replaces its older one. `createWorker` null (no Worker in
 * this environment) or a worker that fails to load: small texts still parse on
 * the UI thread, everything larger is shown plain.
 *
 * Finished answers' results are cached HERE, on the UI thread (a small LRU
 * keyed on the exact text), so reopening a conversation does not parse twice;
 * the worker keeps the per-segment cache for streaming.
 */
export function createMarkdownParser(createWorker: (() => WorkerLike) | null): MarkdownParser {
  let worker: WorkerLike | null = null;
  let ready = false;
  let broken = createWorker === null;
  let restarts = 0;
  let nextId = 1;
  const queue: Pending[] = [];
  let inflight: Pending | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null; // the running parse's timeout
  let startupTimer: ReturnType<typeof setTimeout> | null = null;
  const tooSlow: string[] = [];
  const cache = new Map<string, MdDocument | null>();
  let cacheChars = 0;

  const isTooSlow = (text: string, streaming: boolean): boolean =>
    streaming ? tooSlow.some((slow) => text.startsWith(slow)) : tooSlow.includes(text);

  const remember = (text: string, doc: MdDocument | null) => {
    cache.set(text, doc);
    cacheChars += text.length;
    while (
      cache.size > RESULT_CACHE_MAX_ENTRIES ||
      (cacheChars > RESULT_CACHE_MAX_CHARS && cache.size > 1)
    ) {
      const oldest = cache.keys().next().value as string;
      cache.delete(oldest);
      cacheChars -= oldest.length;
    }
  };

  const clearTimers = () => {
    if (timer !== null) clearTimeout(timer);
    if (startupTimer !== null) clearTimeout(startupTimer);
    timer = null;
    startupTimer = null;
  };

  const discardWorker = () => {
    worker?.terminate();
    worker = null;
    ready = false;
    clearTimers();
  };

  /** Everything waiting is shown plain and large texts stay plain for the session. */
  const giveUp = () => {
    broken = true;
    discardWorker();
    const waiting = [inflight, ...queue].filter((p): p is Pending => p !== null);
    inflight = null;
    queue.length = 0;
    for (const p of waiting) p.resolve(null);
  };

  /** A worker error or a failed start: replace it a few times, then give up for the session. */
  const workerFailed = () => {
    const wasReady = ready;
    discardWorker();
    restarts++;
    if (restarts > MARKDOWN_WORKER_MAX_RESTARTS) {
      giveUp();
      return;
    }
    if (inflight !== null) {
      if (wasReady) {
        // The worker was running it when it died: this text is the likely cause,
        // so it is not replayed; it stays plain.
        const crashed = inflight;
        inflight = null;
        tooSlow.push(crashed.text);
        if (tooSlow.length > TOO_SLOW_MAX) tooSlow.shift();
        crashed.resolve(null);
      } else {
        queue.unshift(inflight); // never started: it goes again on the fresh worker
        inflight = null;
      }
    }
    pump();
  };

  const startParseTimer = () => {
    if (timer !== null || inflight === null) return;
    timer = setTimeout(() => {
      // Too slow: kill the worker (a fresh one starts with the next request)
      // and show this text plain, now and on every later render.
      const slow = inflight;
      discardWorker();
      inflight = null;
      if (slow) {
        tooSlow.push(slow.text);
        if (tooSlow.length > TOO_SLOW_MAX) tooSlow.shift();
        slow.resolve(null);
      }
      pump();
    }, MARKDOWN_WORKER_TIMEOUT_MS);
  };

  const pump = (): void => {
    if (broken || inflight !== null || queue.length === 0) return;
    if (worker === null) {
      let w: WorkerLike;
      try {
        w = (createWorker as () => WorkerLike)();
      } catch {
        workerFailed();
        return;
      }
      worker = w;
      ready = false;
      w.onmessage = (event) => {
        if (worker !== w) return;
        const data = event.data as MarkdownWorkerReply | MarkdownWorkerReady;
        if ("ready" in data) {
          ready = true;
          if (startupTimer !== null) clearTimeout(startupTimer);
          startupTimer = null;
          startParseTimer(); // a parse already waiting is timed from now, not from the start-up
          return;
        }
        if (inflight === null || data.id !== inflight.id) return;
        const done = inflight;
        inflight = null;
        if (timer !== null) clearTimeout(timer);
        timer = null;
        restarts = 0; // a worker that answers is a working worker
        if (!done.options.streaming) remember(done.text, data.doc);
        done.resolve(data.doc);
        pump();
      };
      w.onerror = () => {
        if (worker === w) workerFailed();
      };
      startupTimer = setTimeout(() => {
        if (worker === w && !ready) workerFailed();
      }, MARKDOWN_WORKER_STARTUP_TIMEOUT_MS);
    }
    const req = queue.shift() as Pending;
    inflight = req;
    const message: MarkdownWorkerRequest = {
      id: req.id,
      text: req.text,
      streaming: req.options.streaming,
    };
    worker.postMessage(message);
    if (ready) startParseTimer();
  };

  const lineCount = (text: string): number => {
    let n = 1;
    for (let i = text.indexOf("\n"); i !== -1; i = text.indexOf("\n", i + 1)) n++;
    return n;
  };

  const parseSync = (text: string, options: MarkdownParseOptions) => {
    if (text.length > MAX_MARKDOWN_CHARS) return null;
    if (!options.streaming && cache.has(text)) return cache.get(text) ?? null;
    if (isTooSlow(text, options.streaming)) return null;
    if (text.length <= MARKDOWN_SYNC_LIMIT_CHARS && lineCount(text) <= MARKDOWN_SYNC_LIMIT_LINES) {
      // parseMarkdown refuses pathological text itself (null, shown plain). A larger text
      // is not scanned here: the scan is linear in its length and would run on the UI
      // thread every frame; the worker's parseMarkdown refuses it the same way.
      return parseMarkdown(text, { streaming: false });
    }
    return broken ? null : undefined;
  };

  const cancel = (key: string) => {
    for (let i = queue.length - 1; i >= 0; i--) {
      if (queue[i].options.key === key) queue.splice(i, 1)[0].resolve(null);
    }
  };

  return {
    parseSync,
    cancel,
    parse(text, options) {
      const now = parseSync(text, options);
      if (now !== undefined) return Promise.resolve(now);
      return new Promise<MdDocument | null>((resolve) => {
        if (options.key !== undefined) cancel(options.key);
        queue.push({ id: nextId++, text, options, resolve });
        pump();
      });
    },
  };
}
