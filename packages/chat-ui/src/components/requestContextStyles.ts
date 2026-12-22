import type { CSSProperties } from "react";

/** Shared look of the DEBUG "Context sent" block's parts. */
export const REQUEST_CONTEXT_TEXT: CSSProperties = {
  margin: 0,
  whiteSpace: "pre-wrap",
  wordBreak: "break-word",
  color: "var(--color-text-secondary)",
  fontFamily: "var(--font-mono)",
  fontSize: 10,
  maxHeight: 280,
  overflowY: "auto",
};
