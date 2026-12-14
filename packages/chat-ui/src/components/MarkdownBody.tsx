import type { MarkdownParser } from "../markdownParser";
import MarkdownBoundary from "./MarkdownBoundary";
import MarkdownContent from "./MarkdownContent";

interface Props {
  /** The answer as the model wrote it (raw Markdown). */
  text: string;
  /** The answer is still streaming in: re-parse at most once per animation frame. */
  streaming?: boolean;
  /** Where the parse runs (default: the app's Web Worker); tests inject a fake. */
  parser?: MarkdownParser;
}

/**
 * An assistant answer drawn as Markdown with CollHive's own styles.
 * The text is parsed by `@collhive/chat-core`'s allow-list — raw HTML shows as
 * text, images never load, only https/http/mailto become links — and drawn
 * as plain React elements; nothing here sets HTML. Beyond a small text the
 * parse runs in a Web Worker (`markdownParser.ts`); text too long, too odd or
 * too slow to parse, and anything that throws while drawing, is shown as plain
 * text.
 */
export default function MarkdownBody({ text, streaming = false, parser }: Props) {
  return (
    <MarkdownBoundary text={text}>
      <MarkdownContent text={text} streaming={streaming} parser={parser} />
    </MarkdownBoundary>
  );
}
