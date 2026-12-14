import type { WorkerLike } from "./markdownParser";

/**
 * The Markdown parse worker for a web build (Next / webpack): a module worker
 * served from the app's own origin. Imported by `apps/web` only, so the
 * Electron renderer's bundler never sees this `new Worker(new URL(...))`.
 */
export function createMarkdownWorker(): WorkerLike {
  return new Worker(new URL("./markdown.worker.ts", import.meta.url), {
    type: "module",
  }) as unknown as WorkerLike;
}
