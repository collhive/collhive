import type { MdDocument } from "@collhive/chat-core";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { defaultMarkdownParser } from "../defaultMarkdownParser";
import { useFrameThrottledText } from "../hooks/useFrameThrottledText";
import type { MarkdownParser } from "../markdownParser";
import MarkdownBlock from "./MarkdownBlock";

interface Props {
  text: string;
  streaming: boolean;
  /** Where the parse runs; tests pass a synchronous fake. Default: the app's worker. */
  parser?: MarkdownParser;
}

interface Settled {
  /** The text this result is for. */
  text: string;
  doc: MdDocument | null;
}

/**
 * The parse and the blocks of `MarkdownBody` (which wraps this in its error
 * boundary). The text is shown plain until its first parse comes back, then as
 * the latest parsed result (kept on screen while the next parse is pending); a
 * parse that is slow (or refused) leaves it plain.
 * The UI thread never waits for micromark beyond a small text.
 */
export default function MarkdownContent({ text, streaming, parser }: Props) {
  const p = parser ?? defaultMarkdownParser();
  const key = useId();
  const shown = useFrameThrottledText(text, streaming);
  // Cheap or known results (a small text, a cached one, one the pre-checks refuse) arrive at once.
  const now = useMemo(() => p.parseSync?.(shown, { streaming }), [p, shown, streaming]);
  const [settled, setSettled] = useState<Settled | null>(null);

  useEffect(() => {
    if (now !== undefined) return;
    let live = true; // the latest request wins: an older answer is dropped
    p.parse(shown, { streaming, key }).then((doc) => {
      if (live) setSettled({ text: shown, doc });
    });
    return () => {
      live = false;
      // The bubble moved on or went away: its queued request must not keep the
      // streaming answer's parse waiting behind it.
      p.cancel?.(key);
    };
  }, [p, shown, streaming, now, key]);

  // While a worker parse is pending the latest formatted result stays on screen
  // (a streamed answer crossing 4 KB must not flash to plain text); plain only
  // when a result really is null, or nothing has been parsed yet.
  const lastDoc = useRef<MdDocument | null>(null);
  let doc: MdDocument | null;
  if (now !== undefined) doc = now;
  else if (settled !== null && settled.text === shown) doc = settled.doc;
  else doc = lastDoc.current;
  lastDoc.current = doc;
  if (doc === null) return <div style={{ whiteSpace: "pre-wrap" }}>{shown}</div>;
  return (
    <div className="chat-md" data-testid="markdown-body">
      {doc.blocks.map((block, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: rebuilt as a whole on every parse; unchanged blocks are memoised
        <MarkdownBlock key={i} block={block} />
      ))}
    </div>
  );
}
