import type { UserChoicePrompt as UserChoicePromptState } from "@collhive/chat-core";
import {
  canSubmitSecret,
  secretTargetLine,
  USER_CHOICE_SECRET_ANNOUNCEMENT,
  USER_CHOICE_SECRET_FIELD_LABEL,
  USER_CHOICE_SECRET_MAX_CHARS,
  USER_CHOICE_SECRET_PRIVACY,
  USER_CHOICE_SKIP_LABEL,
  USER_CHOICE_SUBMIT_LABEL,
} from "@collhive/chat-core";
import { type CSSProperties, useEffect, useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";
import { QUESTION_CARD_ATTR } from "../questionCard";

interface Props {
  prompt: UserChoicePromptState;
  /** Submit the typed value (`secretValue`), or Skip (`declined`). */
  onAnswer: (reply: { secretValue?: string; declined?: boolean }) => void;
}

const visuallyHiddenStyle: CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  margin: -1,
  padding: 0,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

/**
 * The `ask_user` tool's SECRET question (decision 2026-12-29): the assistant needs a password or a
 * one-time code for a tool, and must never see it. The card shows the question, what the value
 * is, the tool that will use it and the site it is for, ONE masked field
 * (`type="password"`, `autocomplete="off"`) and Submit / Skip, and says in plain words that the
 * assistant will not see what is typed.
 *
 * The typed value lives only in this component's state until Submit: it is sent once on the
 * `user_choice_reply` frame and cleared, never kept in a turn, the cache or a log. The question,
 * the label, the tool and the site are PLAIN TEXT the model wrote: rendered as text nodes.
 */
export default function SecretQuestionPrompt({ prompt, onAnswer }: Props) {
  const [value, setValue] = useState("");
  const [announcement, setAnnouncement] = useState("");
  const secret = prompt.secret;

  // biome-ignore lint/correctness/useExhaustiveDependencies: once per question, not on every render
  useEffect(() => {
    setAnnouncement(`${USER_CHOICE_SECRET_ANNOUNCEMENT} ${prompt.question}`);
  }, [prompt.requestId]);

  if (!secret) return null;
  const fieldId = `secret-question-${prompt.requestId}`;
  const canSubmit = canSubmitSecret(value);

  function submit() {
    if (!canSubmit) return;
    onAnswer({ secretValue: value });
    setValue("");
  }

  return (
    <fieldset
      data-testid="secret-question-prompt"
      {...{ [QUESTION_CARD_ATTR]: "" }}
      tabIndex={-1}
      style={{
        margin: "6px 0",
        padding: "10px 14px 12px",
        minWidth: 0,
        border: "1px solid var(--color-border-accent)",
        background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
        fontSize: 13,
        color: "var(--color-text-primary)",
      }}
    >
      <legend style={{ padding: "0 6px", fontWeight: 600, lineHeight: 1.4 }}>
        {prompt.question}
      </legend>
      <span aria-live="polite" role="status" style={visuallyHiddenStyle}>
        {announcement}
      </span>
      <div style={{ fontSize: 12, color: "var(--color-text-secondary)", overflowWrap: "anywhere" }}>
        {secretTargetLine(secret)}
      </div>
      <label
        htmlFor={fieldId}
        style={{ display: "block", marginTop: 8, fontWeight: 600, overflowWrap: "anywhere" }}
      >
        {secret.label}
        <span style={visuallyHiddenStyle}> ({USER_CHOICE_SECRET_FIELD_LABEL})</span>
      </label>
      <input
        id={fieldId}
        type="password"
        autoComplete="off"
        autoCorrect="off"
        autoCapitalize="off"
        spellCheck={false}
        data-1p-ignore=""
        data-lpignore="true"
        maxLength={USER_CHOICE_SECRET_MAX_CHARS}
        value={value}
        className="chat-field"
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            submit();
          }
        }}
        style={{
          display: "block",
          width: "100%",
          boxSizing: "border-box",
          marginTop: 4,
          minHeight: 30,
          border: "1px solid var(--color-border-dark)",
          background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          color: "var(--color-text-primary)",
          padding: "0 10px",
          fontSize: 13,
        }}
      />
      <div
        style={{
          fontSize: 11,
          color: "var(--color-text-secondary)",
          fontStyle: "italic",
          marginTop: 6,
        }}
      >
        {USER_CHOICE_SECRET_PRIVACY}
      </div>
      <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
        <button
          type="button"
          onClick={submit}
          disabled={!canSubmit}
          style={chatButtonStyle("primary", { small: true, disabled: !canSubmit })}
        >
          {USER_CHOICE_SUBMIT_LABEL}
        </button>
        <button
          type="button"
          onClick={() => {
            setValue("");
            onAnswer({ declined: true });
          }}
          style={chatButtonStyle("ghost", { small: true })}
        >
          {USER_CHOICE_SKIP_LABEL}
        </button>
      </div>
    </fieldset>
  );
}
