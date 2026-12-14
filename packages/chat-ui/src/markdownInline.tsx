import type { MdInline } from "@collhive/chat-core";
import type { ReactNode } from "react";

/**
 * Draws a run of inline Markdown nodes. The tree is already allow-listed by
 * `parseMarkdown`: the only element that can carry an address is
 * a `link`, whose `href` was checked there, and every string goes in as a
 * React text child — never as HTML.
 */
export function renderInlines(nodes: MdInline[]): ReactNode[] {
  return nodes.map((node, i) => {
    // The run is rebuilt as a whole on every parse and never reordered.
    const key = i;
    switch (node.type) {
      case "text":
        return node.value;
      case "strong":
        return <strong key={key}>{renderInlines(node.children)}</strong>;
      case "emphasis":
        return <em key={key}>{renderInlines(node.children)}</em>;
      case "delete":
        return <del key={key}>{renderInlines(node.children)}</del>;
      case "inlineCode":
        return (
          <code key={key} className="chat-md-code">
            {node.value}
          </code>
        );
      case "break":
        return <br key={key} />;
      case "link":
        return (
          <span key={key}>
            <a
              className="chat-md-link"
              href={node.href}
              target="_blank"
              rel="noopener noreferrer nofollow"
              title={node.href}
            >
              {renderInlines(node.children)}
            </a>
            {node.host !== null && <span className="chat-md-host"> ({node.host})</span>}
          </span>
        );
      default:
        return null;
    }
  });
}
