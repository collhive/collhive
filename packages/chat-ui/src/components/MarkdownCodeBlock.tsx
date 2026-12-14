import CopyButton from "./CopyButton";

interface Props {
  value: string;
  lang: string | null;
}

/** A fenced or indented code block: monospace, scrolls sideways, with a Copy button. */
export default function MarkdownCodeBlock({ value, lang }: Props) {
  return (
    <div className="chat-md-codeblock">
      <div className="chat-md-codehead">
        <span className="chat-md-codelang">{lang ?? ""}</span>
        <CopyButton getText={() => value} title="Copy code" />
      </div>
      {/* Focusable so the keyboard can scroll a wide block. */}
      {/* biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard */}
      <pre className="chat-md-pre" tabIndex={0}>
        <code>{value}</code>
      </pre>
    </div>
  );
}
