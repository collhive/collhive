import type { ToolLimitPrompt as ToolLimitPromptState } from "@collhive/chat-core";
import {
  TOOL_LIMIT_CONTINUE_LABEL,
  TOOL_LIMIT_STOP_LABEL,
  toolLimitPromptText,
} from "@collhive/chat-core";
import { QUESTION_CARD_ATTR } from "../questionCard";

interface Props {
  prompt: ToolLimitPromptState;
  /** Continue (`true`) or Stop here (`false`). */
  onAnswer: (shouldContinue: boolean) => void;
}

/**
 * The soft tool-call limit's pause, inline in the assistant's
 * bubble: "The assistant has made N tool calls for this answer. Continue?"
 * with **Continue** and **Stop here**. Never a modal, no typed input. The
 * turn is paused and holds no task: the question has no
 * time limit and stays until it is answered, from this or another device.
 *
 * Accessibility: a labelled `<fieldset>` (an implicit group) whose question is a polite live region.
 * The fieldset is focusable (`tabIndex=-1`): the screen focuses the card itself on open, or on a
 * live pause unless the employee is typing - never a button, so a stray Enter cannot answer
 * (decision 2026-12-06).
 */
export default function ToolLimitPrompt({ prompt, onAnswer }: Props) {
  const question = toolLimitPromptText(prompt.callsMade);
  const button = {
    padding: "3px 10px",
    border: "1px solid var(--color-border-dark)",
    background: "transparent",
    fontSize: 12,
    fontWeight: 600,
    cursor: "pointer",
  } as const;

  return (
    <fieldset
      aria-label="Continue with more tool calls?"
      data-testid="tool-limit-prompt"
      {...{ [QUESTION_CARD_ATTR]: "" }}
      tabIndex={-1}
      style={{
        border: "none",
        padding: 0,
        minWidth: 0,
        marginTop: 6,
        marginBottom: 6,
        marginLeft: 0,
        marginRight: 0,
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 10,
        fontSize: 12,
        color: "var(--color-text-secondary)",
      }}
    >
      <span aria-live="polite">{question}</span>
      <button
        type="button"
        onClick={() => onAnswer(true)}
        style={{ ...button, color: "var(--color-accent-text)" }}
      >
        {TOOL_LIMIT_CONTINUE_LABEL}
      </button>
      <button
        type="button"
        onClick={() => onAnswer(false)}
        style={{ ...button, color: "var(--color-text-secondary)" }}
      >
        {TOOL_LIMIT_STOP_LABEL}
      </button>
    </fieldset>
  );
}
