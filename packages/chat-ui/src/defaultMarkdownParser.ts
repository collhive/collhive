import { createMarkdownParser, type MarkdownParser, type WorkerLike } from "./markdownParser";

type WorkerFactory = () => WorkerLike;

let factory: WorkerFactory | null = null;
let shared: MarkdownParser | null = null;

/**
 * An app registers how its bundler makes the Markdown parse worker, once, at
 * startup: the web app uses `markdownWorkerWeb`, the Electron
 * renderer an inline (blob) worker, because a `file://` page cannot construct a
 * worker from a script file. An app that registers none (a server render, a
 * test, a native app) parses only small texts and shows the rest plain.
 */
export function setMarkdownWorkerFactory(next: WorkerFactory | null): void {
  factory = next;
  shared = null;
}

/** The app's one parser: a long-lived worker shared by every bubble (see `createMarkdownParser`). */
export function defaultMarkdownParser(): MarkdownParser {
  if (shared === null) {
    shared = createMarkdownParser(
      factory === null || typeof Worker === "undefined" ? null : factory
    );
  }
  return shared;
}
