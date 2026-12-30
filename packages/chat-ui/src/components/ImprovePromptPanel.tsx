import { useEffect, useRef } from "react";
import { type ImprovePhase, isUnchanged } from "../hooks/useImprovePrompt";

/**
 * The suggestion above the composer: what changed and why (one line each), then the rewrite as
 * plain text, with Use and Keep mine. A blocked draft shows the chat policy's refusal instead;
 * a call that is running shows a spinner and Keep mine; a call that failed shows one sentence and Try again; a draft that needed nothing says so.
 * Esc and Keep mine close it (also while the call runs: its late result is dropped). The draft is changed only by Use.
 */
interface Props {
  phase: ImprovePhase;
  onUse: (rewrite: string) => void;
  onKeep: () => void;
  onRetry: () => void;
}

const primaryButton = {
  border: "none",
  background: "var(--color-warm-authority)",
  color: "var(--color-on-accent)",
  padding: "5px 14px",
  fontSize: 12,
  cursor: "pointer",
  fontFamily: "inherit",
} as const;

const secondaryButton = {
  border: "1px solid var(--color-border-dark)",
  background: "transparent",
  color: "var(--color-text-primary)",
  padding: "5px 14px",
  fontSize: 12,
  cursor: "pointer",
  fontFamily: "inherit",
} as const;

export default function ImprovePromptPanel({ phase, onUse, onKeep, onRetry }: Props) {
  const panelRef = useRef<HTMLElement>(null);
  const open = phase.kind !== "idle";

  // The panel takes focus when it opens, so Esc and the keyboard act on it.
  useEffect(() => {
    if (open) panelRef.current?.focus();
  }, [open]);

  // Esc closes it, and is listened for only while the panel is drawn: before that it belongs to
  // the `/` picker and the ghost suggestion.
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onKeep();
      }
    };
    document.addEventListener("keydown", onKey, true);
    return () => document.removeEventListener("keydown", onKey, true);
  }, [open, onKeep]);

  if (phase.kind === "idle") return null;

  const body = () => {
    if (phase.kind === "running") {
      return (
        <>
          <p
            data-testid="improve-prompt-loading"
            role="status"
            style={{ margin: 0, fontSize: 13, display: "flex", alignItems: "center", gap: 8 }}
          >
            <span className="chat-improve-prompt-spin" style={{ display: "inline-flex" }}>
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none">
                <path
                  d="M8 2a6 6 0 1 0 6 6"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                />
              </svg>
            </span>
            Improving your prompt…
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" onClick={onKeep} style={secondaryButton}>
              Keep mine
            </button>
          </div>
        </>
      );
    }
    if (phase.kind === "error") {
      return (
        <>
          <p role="alert" style={{ margin: 0, fontSize: 13, color: "var(--color-error)" }}>
            {phase.message}
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" onClick={onRetry} style={primaryButton}>
              Try again
            </button>
            <button type="button" onClick={onKeep} style={secondaryButton}>
              Keep mine
            </button>
          </div>
        </>
      );
    }
    const { result } = phase;
    if (result.blocked) {
      return (
        <>
          <p
            data-testid="improve-prompt-blocked"
            style={{ margin: 0, fontSize: 13, whiteSpace: "pre-wrap" }}
          >
            {result.message}
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" onClick={onKeep} style={secondaryButton}>
              Keep mine
            </button>
          </div>
        </>
      );
    }
    if (isUnchanged(result, phase.draft)) {
      return (
        <>
          <p data-testid="improve-prompt-clear" style={{ margin: 0, fontSize: 13 }}>
            Your prompt is already clear.
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" onClick={onKeep} style={secondaryButton}>
              Keep mine
            </button>
          </div>
        </>
      );
    }
    const rewrite = result.rewrite ?? "";
    const changes = result.changes ?? [];
    return (
      <>
        {changes.length > 0 && (
          <ul
            aria-label="What changed and why"
            style={{ margin: 0, paddingLeft: 18, display: "grid", gap: 2, fontSize: 12 }}
          >
            {changes.map((c) => (
              <li key={c.text} data-testid="improve-prompt-change">
                {c.text}
              </li>
            ))}
          </ul>
        )}
        <div
          data-testid="improve-prompt-rewrite"
          style={{
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
            fontSize: 13,
            maxHeight: 220,
            overflowY: "auto",
            padding: "8px 10px",
            border: "1px solid var(--color-border-dark)",
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          }}
        >
          {rewrite}
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button
            type="button"
            data-testid="improve-prompt-use"
            onClick={() => onUse(rewrite)}
            style={primaryButton}
          >
            Use
          </button>
          <button type="button" onClick={onKeep} style={secondaryButton}>
            Keep mine
          </button>
        </div>
      </>
    );
  };

  return (
    <section
      ref={panelRef}
      aria-label="Suggested prompt"
      tabIndex={-1}
      data-testid="improve-prompt-panel"
      style={{
        margin: "8px 12px 0",
        padding: 12,
        display: "grid",
        gap: 10,
        border: "1px solid var(--color-border-accent)",
        outline: "none",
        maxHeight: "50vh",
        overflowY: "auto",
      }}
    >
      <h3 style={{ margin: 0, fontSize: 12, fontWeight: 600 }}>Suggested prompt</h3>
      {body()}
    </section>
  );
}
