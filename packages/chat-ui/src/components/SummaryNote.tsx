import {
  SUMMARY_EMPTY_TEXT,
  SUMMARY_ERROR_TEXT,
  SUMMARY_HIDE_LABEL,
  SUMMARY_LOADING_TEXT,
  SUMMARY_NOTE_TEXT,
  SUMMARY_SHOW_LABEL,
  useSummaryToggle,
} from "@collhive/chat-core";
import { History } from "lucide-react";

interface Props {
  /** Reads the conversation's summary text (`GET /api/conversations/{id}/summary`). */
  load: () => Promise<string>;
  /** Moves when the summary is rewritten; an open summary is read again. */
  version?: number;
}

/**
 * The thread's quiet line when older messages were summarised,
 * styled like the title-generated note, with a "Show summary" toggle that
 * reveals the text the model is given in place of those messages.
 */
export default function SummaryNote({ load, version = 0 }: Props) {
  const { open, status, text, toggle } = useSummaryToggle(load, version);
  return (
    <div
      data-testid="summary-note"
      style={{
        textAlign: "center",
        fontSize: 11,
        fontStyle: "italic",
        fontFamily: "var(--font-mono)",
        color: "var(--color-text-secondary)",
        margin: "4px 0",
      }}
    >
      <History size={12} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 4 }} />
      {SUMMARY_NOTE_TEXT}
      {" · "}
      <button
        type="button"
        onClick={toggle}
        aria-expanded={open}
        style={{
          background: "none",
          border: "none",
          padding: 0,
          font: "inherit",
          color: "var(--color-accent-text)",
          cursor: "pointer",
          textDecoration: "underline",
        }}
      >
        {open ? SUMMARY_HIDE_LABEL : SUMMARY_SHOW_LABEL}
      </button>
      {open && (
        <div
          data-testid="summary-text"
          aria-live="polite"
          style={{
            margin: "8px auto 0",
            maxWidth: 640,
            padding: "8px 12px",
            textAlign: "left",
            fontStyle: "normal",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            lineHeight: 1.5,
            border: "1px solid var(--color-composer-border)",
            color: "var(--color-text-primary)",
          }}
        >
          {status === "ready" && text !== null
            ? text
            : status === "empty"
              ? SUMMARY_EMPTY_TEXT
              : status === "error"
                ? SUMMARY_ERROR_TEXT
                : SUMMARY_LOADING_TEXT}
        </div>
      )}
    </div>
  );
}
