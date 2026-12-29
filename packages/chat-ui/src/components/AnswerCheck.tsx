import type { AnswerCheckOut } from "@collhive/types";
import { useCallback, useEffect, useRef, useState } from "react";
import { highlightQuote } from "../answerQuote";
import AnswerCheckGlyph from "./AnswerCheckGlyph";
import UsageLine from "./UsageLine";

/** How often a check that was running when the page loaded is read again. */
const POLL_MS = 3000;

const VERDICT: Record<
  NonNullable<AnswerCheckOut["verdict"]>,
  { label: string; color: string; summary: string }
> = {
  holds_up: {
    label: "Holds up",
    color: "var(--color-success)",
    summary: "No significant problem was found.",
  },
  doubts: {
    label: "Doubts",
    color: "var(--color-warning)",
    summary: "The check has doubts about this answer.",
  },
  likely_wrong: {
    label: "Likely wrong",
    color: "var(--color-error)",
    summary: "The check thinks this answer is probably wrong.",
  },
};

const SEVERITY_COLOR: Record<string, string> = {
  critical: "var(--color-error)",
  major: "var(--color-warning)",
  minor: "var(--color-text-secondary)",
};

interface Props {
  messageId: string;
  /** What the server read with the conversation; `undefined` for an answer streamed just now. */
  initial: AnswerCheckOut | null | undefined;
  /** Runs the check and resolves to its stored result; rejects when it could not be done. */
  onCheck: (messageId: string) => Promise<AnswerCheckOut>;
  /** Reads the answer's state (null: it offers no check). */
  onRead: (messageId: string) => Promise<AnswerCheckOut | null>;
  /** Changes when the answer's text does (a Continue): the state is read again. */
  version?: number;
  /** The element holding the rendered answer, for the quote highlight. */
  getAnswerRoot: () => HTMLElement | null;
}

/**
 * The Answer check under an answer: an icon button that asks a second model to review the
 * answer, a spinner while it runs, then the verdict as an icon (thumbs-up / warning / thumbs-
 * down) that opens the list of issues. Drawn only where the server says a check is available
 * or has a result. A check that was running at load is read again until it settles.
 */
const REFUSALS: Record<string, string> = {
  check_too_long: "This answer is too long for the check model.",
  check_no_model: "This persona has no model set up to check answers.",
  check_not_available: "This answer cannot be checked.",
};

/** What a refused check says: its own reason when the server named one, else the generic retry. */
function refusalMessage(err: unknown): string {
  const code = (err as { detail?: { code?: unknown } } | null)?.detail?.code;
  return (
    (typeof code === "string" ? REFUSALS[code] : undefined) ??
    "The answer could not be checked right now. Try again in a moment."
  );
}

export default function AnswerCheck({
  messageId,
  initial,
  version,
  onCheck,
  onRead,
  getAnswerRoot,
}: Props) {
  const [state, setState] = useState<AnswerCheckOut | null | undefined>(initial);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  // The handlers are the caller's inline functions: kept in refs so a new identity on each render
  // never restarts the reads.
  const onReadRef = useRef(onRead);
  const onCheckRef = useRef(onCheck);
  onReadRef.current = onRead;
  onCheckRef.current = onCheck;
  const iconRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLElement>(null);
  const [activeQuote, setActiveQuote] = useState<number | null>(null);

  // An answer streamed in this session (or whose text changed): read its state once.
  // biome-ignore lint/correctness/useExhaustiveDependencies: `version` re-runs the read when the text changes
  useEffect(() => {
    if (initial !== undefined) return;
    let live = true;
    void onReadRef
      .current(messageId)
      .then((s) => live && setState(s))
      .catch(() => live && setState(null));
    return () => {
      live = false;
    };
  }, [initial, messageId, version]);

  // A running check (another tab, or before a reload): read until it changes.
  const running = state?.state === "running";
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => {
      void onReadRef
        .current(messageId)
        .then((s) => setState(s))
        .catch(() => undefined);
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [running, messageId]);

  const close = useCallback(() => {
    setOpen(false);
    setActiveQuote(null);
    iconRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return;
    panelRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        close();
      }
    };
    document.addEventListener("keydown", onKey, true);
    return () => document.removeEventListener("keydown", onKey, true);
  }, [open, close]);

  async function run() {
    setError(null);
    setState({ state: "running", issues: [] });
    try {
      const result = await onCheckRef.current(messageId);
      setState(result);
      if (result.state === "done") setOpen(true);
    } catch (err) {
      // Another click may already hold it, or a verdict may exist: ask the server first.
      try {
        const current = await onReadRef.current(messageId);
        if (current && current.state !== "available") {
          setState(current);
          return;
        }
      } catch {
        /* fall through to the message */
      }
      setState({ state: "available", issues: [] });
      setError(refusalMessage(err));
    }
  }

  if (!state || state.state === undefined) return null;

  const verdict = state.state === "done" ? (state.verdict ?? null) : null;
  const meta = verdict ? VERDICT[verdict] : null;
  const issues = state.issues ?? [];

  return (
    <div
      style={{ position: "relative", display: "flex", alignItems: "center", gap: 6 }}
      data-testid="answer-check"
    >
      {state.state === "available" && (
        <button
          type="button"
          ref={iconRef}
          aria-label="Check this answer"
          title="Check this answer"
          onClick={() => void run()}
          style={iconButtonStyle("var(--color-text-secondary)")}
        >
          <AnswerCheckGlyph verdict={null} />
        </button>
      )}
      {state.state === "running" && (
        <span
          role="status"
          aria-label="Checking this answer"
          title="Checking this answer"
          style={iconButtonStyle("var(--color-text-secondary)")}
        >
          <span className="chat-answer-check-spin" style={{ display: "inline-flex" }}>
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none">
              <path
                d="M8 2a6 6 0 1 0 6 6"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
              />
            </svg>
          </span>
        </span>
      )}
      {meta && (
        <button
          type="button"
          ref={iconRef}
          aria-label={`Answer check: ${meta.label}`}
          title={`Answer check: ${meta.label}`}
          aria-expanded={open}
          onClick={() => (open ? close() : setOpen(true))}
          style={iconButtonStyle(meta.color)}
        >
          <AnswerCheckGlyph verdict={verdict} />
        </button>
      )}
      {error && (
        <span role="alert" style={{ color: "var(--color-error)", fontSize: 11 }}>
          {error}
        </span>
      )}
      {open && meta && (
        <section
          ref={panelRef}
          aria-label="Answer check"
          tabIndex={-1}
          data-testid="answer-check-panel"
          style={{
            position: "absolute",
            zIndex: 5,
            marginTop: 8,
            top: "100%",
            left: 0,
            width: "min(560px, 90vw)",
            background: "var(--color-surface-elevated, var(--color-surface))",
            border: "1px solid var(--color-border)",
            borderRadius: "var(--radius-md, 8px)",
            padding: 12,
            display: "flex",
            flexDirection: "column",
            gap: 10,
            outline: "none",
          }}
        >
          <div style={{ color: meta.color, fontWeight: 600, fontSize: 13 }}>{meta.label}</div>
          {issues.length === 0 ? (
            <div style={{ fontSize: 13 }}>{meta.summary}</div>
          ) : (
            <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 10 }}>
              {issues.map((issue, i) => (
                <li
                  key={`${issue.quote}|${issue.problem}`}
                  data-testid="answer-check-issue"
                  style={{ fontSize: 13 }}
                >
                  <span
                    style={{
                      color: SEVERITY_COLOR[issue.severity],
                      fontSize: 11,
                      fontWeight: 600,
                      textTransform: "uppercase",
                      marginRight: 8,
                    }}
                  >
                    {issue.severity}
                  </span>
                  {issue.quote &&
                    (issue.quote_matched === false ? (
                      <span style={{ fontStyle: "italic" }}>“{issue.quote}”</span>
                    ) : (
                      <button
                        type="button"
                        aria-pressed={activeQuote === i}
                        title="Show in the answer"
                        onClick={() => {
                          setActiveQuote(i);
                          highlightQuote(getAnswerRoot(), issue.quote);
                        }}
                        style={{
                          background: "none",
                          border: "none",
                          padding: 0,
                          cursor: "pointer",
                          color: "var(--color-text-primary)",
                          fontStyle: "italic",
                          textDecoration: "underline dotted",
                          textAlign: "left",
                          font: "inherit",
                        }}
                      >
                        “{issue.quote}”
                      </button>
                    ))}
                  <div style={{ marginTop: 2 }}>{issue.problem}</div>
                </li>
              ))}
            </ul>
          )}
          {state.usage && <UsageLine usage={state.usage} />}
        </section>
      )}
    </div>
  );
}

function iconButtonStyle(color: string) {
  return {
    background: "none",
    border: "none",
    padding: "2px 4px",
    cursor: "pointer",
    color,
    lineHeight: 1,
    display: "inline-flex",
    alignItems: "center",
  } as const;
}
