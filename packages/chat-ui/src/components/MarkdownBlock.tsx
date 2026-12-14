import type { MdBlock } from "@collhive/chat-core";
import { memo } from "react";
import { renderInlines } from "../markdownInline";
import MarkdownCodeBlock from "./MarkdownCodeBlock";

interface Props {
  block: MdBlock;
  depth?: number;
}

const HEADING_TAGS = { 1: "h2", 2: "h3", 3: "h4", 4: "h5" } as const;

function renderBlocks(blocks: MdBlock[], depth: number) {
  // Rebuilt as a whole on every parse and never reordered.
  // biome-ignore lint/suspicious/noArrayIndexKey: rebuilt as a whole on every parse; unchanged blocks are memoised
  return blocks.map((b, i) => <MarkdownBlock key={i} block={b} depth={depth} />);
}

function same(a: Props, b: Props): boolean {
  // A streamed answer re-parses on every frame; a block that did not change
  // is not drawn again. The trees are small and plain, so comparing them
  // costs far less than rendering them.
  if (a.depth !== b.depth) return false;
  // An unchanged segment of the answer comes back from the parser as the very
  // same object (chat-core caches it), so most blocks are settled by identity.
  return a.block === b.block || JSON.stringify(a.block) === JSON.stringify(b.block);
}

/** One block of a parsed answer, memoised on its content. */
const MarkdownBlock = memo(function MarkdownBlock({ block, depth = 0 }: Props) {
  switch (block.type) {
    case "paragraph":
      return <p className="chat-md-p">{renderInlines(block.children)}</p>;
    case "heading": {
      const Tag = HEADING_TAGS[block.depth];
      return (
        <Tag className={`chat-md-h chat-md-h${block.depth}`}>{renderInlines(block.children)}</Tag>
      );
    }
    case "list": {
      const items = block.items.map((item, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: rebuilt as a whole on every parse
        <li key={i} className={item.checked === null ? undefined : "chat-md-task"}>
          {item.checked !== null && (
            <input
              type="checkbox"
              className="chat-md-check"
              checked={item.checked}
              readOnly
              disabled
              aria-label={item.checked ? "Done" : "Not done"}
            />
          )}
          <div className="chat-md-li">{renderBlocks(item.children, depth + 1)}</div>
        </li>
      ));
      return block.ordered ? (
        <ol className="chat-md-list" start={block.start ?? 1}>
          {items}
        </ol>
      ) : (
        <ul className="chat-md-list">{items}</ul>
      );
    }
    case "blockquote":
      return (
        <blockquote className="chat-md-quote">{renderBlocks(block.children, depth + 1)}</blockquote>
      );
    case "code":
      return <MarkdownCodeBlock value={block.value} lang={block.lang} />;
    case "thematicBreak":
      return <hr className="chat-md-hr" />;
    case "table":
      return (
        // Its own scroll box: a wide table never widens the page. Focusable so
        // the keyboard can scroll it (no landmark role: a long answer has many tables).
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard
        <div className="chat-md-tablewrap" tabIndex={0}>
          <table className="chat-md-table">
            <thead>
              <tr>
                {block.head.map((cell, c) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: fixed columns
                  <th key={c} scope="col" style={{ textAlign: block.align[c] ?? undefined }}>
                    {renderInlines(cell)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => (
                // biome-ignore lint/suspicious/noArrayIndexKey: rebuilt as a whole on every parse
                <tr key={r}>
                  {row.map((cell, c) => (
                    // biome-ignore lint/suspicious/noArrayIndexKey: fixed columns
                    <td key={c} style={{ textAlign: block.align[c] ?? undefined }}>
                      {renderInlines(cell)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
  }
}, same);

export default MarkdownBlock;
