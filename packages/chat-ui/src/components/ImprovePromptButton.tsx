import { Sparkles } from "lucide-react";

/** The composer's "Improve my prompt" control: a small icon button, a spinner while a call runs. */
interface Props {
  running: boolean;
  onClick: () => void;
}

export const IMPROVE_PROMPT_LABEL = "Improve my prompt";

export default function ImprovePromptButton({ running, onClick }: Props) {
  return (
    <button
      type="button"
      data-testid="improve-prompt"
      onClick={onClick}
      disabled={running}
      aria-label={IMPROVE_PROMPT_LABEL}
      aria-busy={running}
      title={IMPROVE_PROMPT_LABEL}
      style={{
        width: 36,
        height: 36,
        flexShrink: 0,
        border: "1px solid var(--color-border-dark)",
        background: "transparent",
        color: "var(--color-text-primary)",
        cursor: running ? "default" : "pointer",
        opacity: running ? 0.6 : 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexDirection: "column",
      }}
    >
      {running ? (
        <span className="chat-improve-prompt-spin" style={{ display: "inline-flex" }}>
          <svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path
              d="M8 2a6 6 0 1 0 6 6"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
          </svg>
        </span>
      ) : (
        <Sparkles size={16} strokeWidth={2} aria-hidden="true" />
      )}
    </button>
  );
}
