import type { UserChoicePrompt as UserChoicePromptState } from "@collhive/chat-core";
import {
  canSubmitUserChoice,
  USER_CHOICE_ANNOUNCEMENT,
  USER_CHOICE_FRAMING,
  USER_CHOICE_OTHER_LABEL,
  USER_CHOICE_OTHER_MAX_CHARS,
  USER_CHOICE_OTHER_PLACEHOLDER,
  USER_CHOICE_SKIP_LABEL,
  USER_CHOICE_SUBMIT_LABEL,
} from "@collhive/chat-core";
import { type CSSProperties, useEffect, useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";
import { QUESTION_CARD_ATTR } from "../questionCard";

interface Props {
  prompt: UserChoicePromptState;
  /** Submit the choice (`answer`, `otherText`), or Skip (`declined`). */
  onAnswer: (reply: { answer?: string[]; otherText?: string | null; declined?: boolean }) => void;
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

const OTHER_KEY = "\u0000other";

/**
 * The `ask_user` tool's question, inline in the assistant's bubble:
 * a radio group (one choice) or checkbox group (several), each option's
 * description under its label, an optional "Other" row with a text field,
 * **Submit** and **Skip**. The turn is paused on the server: the
 * card stays until it is answered, from this or another device, and the server
 * resumes the same run with the answer (or `{declined: true}` after Skip or 24
 * hours).
 *
 * The question and every option are PLAIN TEXT the model wrote: rendered as
 * text nodes, never as markup or links, and the card says they are the
 * assistant's own words.
 *
 * Accessibility: a real `<fieldset>` whose `<legend>` is the question; native
 * radios / checkboxes (arrow keys, Space), Enter in the text field submits;
 * the fieldset is focusable (`tabIndex=-1`) and the screen focuses it (not the
 * first option) on open or a live pause unless the employee is typing (decision 2026-12-06); a polite live region announces it.
 */
export default function UserChoicePrompt({ prompt, onAnswer }: Props) {
  const [selected, setSelected] = useState<string[]>([]);
  const [otherOn, setOtherOn] = useState(false);
  const [otherText, setOtherText] = useState("");
  const [announcement, setAnnouncement] = useState("");

  // The live region is filled after mount so a screen reader announces the change.
  // Focus is moved to the card by the screen, not by the card.
  // biome-ignore lint/correctness/useExhaustiveDependencies: once per question, not on every render
  useEffect(() => {
    setAnnouncement(`${USER_CHOICE_ANNOUNCEMENT} ${prompt.question}`);
  }, [prompt.requestId]);

  const group = `user-choice-${prompt.requestId}`;
  const type = prompt.multiple ? "checkbox" : "radio";
  const canSubmit = canSubmitUserChoice(prompt.multiple, selected, otherOn, otherText);

  function choose(key: string, on: boolean) {
    if (key === OTHER_KEY) {
      setOtherOn(on);
      if (on && !prompt.multiple) setSelected([]);
      return;
    }
    if (prompt.multiple) {
      setSelected((cur) => (on ? [...cur, key] : cur.filter((k) => k !== key)));
      return;
    }
    setSelected(on ? [key] : []);
    setOtherOn(false);
  }

  function submit() {
    if (!canSubmit) return;
    onAnswer({
      // In the order offered.
      answer: prompt.options.map((o) => o.label).filter((label) => selected.includes(label)),
      otherText: otherOn ? otherText.trim() : null,
    });
  }

  const optionRow: CSSProperties = {
    display: "flex",
    alignItems: "flex-start",
    gap: 8,
    padding: "4px 0",
    cursor: "pointer",
  };

  return (
    <fieldset
      data-testid="user-choice-prompt"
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
      <div
        style={{
          fontSize: 11,
          color: "var(--color-text-secondary)",
          fontStyle: "italic",
          marginBottom: 4,
        }}
      >
        {USER_CHOICE_FRAMING}
      </div>

      {prompt.options.map((option, index) => {
        const descriptionId = `${group}-d${index}`;
        return (
          <label key={option.label} style={optionRow}>
            <input
              type={type}
              name={group}
              value={option.label}
              checked={selected.includes(option.label)}
              onChange={(e) => choose(option.label, e.target.checked)}
              aria-describedby={option.description ? descriptionId : undefined}
              style={{ marginTop: 3, accentColor: "var(--color-warm-authority)" }}
            />
            <span style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
              <span style={{ overflowWrap: "anywhere" }}>{option.label}</span>
              {option.description && (
                <span
                  id={descriptionId}
                  style={{
                    fontSize: 12,
                    color: "var(--color-text-secondary)",
                    overflowWrap: "anywhere",
                  }}
                >
                  {option.description}
                </span>
              )}
            </span>
          </label>
        );
      })}

      {prompt.allowOther && (
        <div style={{ ...optionRow, cursor: "default", alignItems: "center", flexWrap: "wrap" }}>
          <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
            <input
              type={type}
              name={group}
              value={OTHER_KEY}
              checked={otherOn}
              onChange={(e) => choose(OTHER_KEY, e.target.checked)}
              style={{ accentColor: "var(--color-warm-authority)" }}
            />
            <span>{USER_CHOICE_OTHER_LABEL}</span>
          </label>
          <input
            type="text"
            aria-label={USER_CHOICE_OTHER_LABEL}
            placeholder={USER_CHOICE_OTHER_PLACEHOLDER}
            maxLength={USER_CHOICE_OTHER_MAX_CHARS}
            value={otherText}
            className="chat-field"
            onChange={(e) => {
              setOtherText(e.target.value);
              // Typing under Other chooses it.
              if (e.target.value.trim() && !otherOn) choose(OTHER_KEY, true);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                submit();
              }
            }}
            style={{
              flex: "1 1 180px",
              minWidth: 0,
              minHeight: 30,
              border: "1px solid var(--color-border-dark)",
              background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
              color: "var(--color-text-primary)",
              padding: "0 10px",
              fontSize: 13,
            }}
          />
        </div>
      )}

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
          onClick={() => onAnswer({ declined: true })}
          style={chatButtonStyle("ghost", { small: true })}
        >
          {USER_CHOICE_SKIP_LABEL}
        </button>
      </div>
    </fieldset>
  );
}
