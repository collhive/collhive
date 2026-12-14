// The Markdown parse, off the UI thread. Takes
// `{id, text, streaming}`, answers `{id, doc}` with the plain-data tree or
// `null`. The segment cache and the streaming budget live here.
import { type ParseBudgetState, parseMarkdown } from "@collhive/chat-core/src/markdown";
import type {
  MarkdownWorkerReady,
  MarkdownWorkerReply,
  MarkdownWorkerRequest,
} from "./markdownParser";

const budgetState: ParseBudgetState = { slowPrefix: null };

self.onmessage = (event: MessageEvent<MarkdownWorkerRequest>) => {
  const { id, text, streaming } = event.data;
  let doc = null;
  try {
    doc = parseMarkdown(text, { streaming, budgetState });
  } catch {
    doc = null;
  }
  const reply: MarkdownWorkerReply = { id, doc };
  (self as unknown as { postMessage(message: unknown): void }).postMessage(reply);
};

// The module has loaded: the client times each parse from here, not from start-up.
const ready: MarkdownWorkerReady = { ready: true };
(self as unknown as { postMessage(message: unknown): void }).postMessage(ready);
