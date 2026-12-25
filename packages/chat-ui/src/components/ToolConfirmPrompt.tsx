import type { ToolConfirmPrompt as ToolConfirmPromptState } from "@collhive/chat-core";
import {
  TOOL_CONFIRM_ANNOUNCEMENT,
  TOOL_CONFIRM_APPROVE_LABEL,
  TOOL_CONFIRM_DECLINE_LABEL,
  TOOL_CONFIRM_DONT_ASK_AGAIN_HINT,
  TOOL_CONFIRM_DONT_ASK_AGAIN_LABEL,
  TOOL_CONFIRM_HEADING,
  TOOL_CONFIRM_HINT,
  TOOL_CONFIRM_SENDING_LABEL,
  TOOL_CONFIRM_SUBTEXT,
  toolConfirmMoreText,
  toolConfirmValue,
} from "@collhive/chat-core";
import { type CSSProperties, useEffect, useId, useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";
import { QUESTION_CARD_ATTR } from "../questionCard";

interface Props {
  prompt: ToolConfirmPromptState;
  /**
   * Approve (`true`) or Decline (`false`) the call. `dontAskAgain` is `true` only
   * for "Approve and don't ask again".
   */
  onRespond: (approved: boolean, dontAskAgain?: boolean) => void;
  /**
   * Say "The assistant is asking you to approve an action." when the card appears.
   * Default true; a list of several cards (the Dashboard) turns it off so opening it
   * is not a burst of announcements.
   */
  announce?: boolean;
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
 * A tool that asks before running, inline in the assistant's bubble:
 * the tool and its server, the arguments (long values shortened by the server),
 * **Approve** and **Decline** (plus **Approve and don't ask again**
 * when the server offers it; that one leads unless the tool is destructive, then
 * plain Approve leads). Nothing has run yet. The turn is paused on the
 * server: the card stays until it is answered, from this or another
 * device; no answer within 24 hours counts as Decline.
 *
 * Every string is PLAIN TEXT: rendered as text nodes, never as markup or links.
 *
 * Accessibility: a real `<fieldset>` whose `<legend>` is the heading (a labelled
 * group), real buttons, a polite live region announcing the card. The fieldset
 * is programmatically focusable (`tabIndex=-1`): opening the conversation, or a
 * live pause while the employee is not typing, focuses the card itself so its
 * heading is read first and Enter cannot approve (decision 2026-12-06).
 */
export default function ToolConfirmPrompt({ prompt, onRespond, announce = true }: Props) {
  const [sent, setSent] = useState<"approve" | "always" | "decline" | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const hintId = useId();

  // The live region is filled after mount so a screen reader announces the change.
  // biome-ignore lint/correctness/useExhaustiveDependencies: once per card, not on every render
  useEffect(() => {
    setAnnouncement(announce ? TOOL_CONFIRM_ANNOUNCEMENT : "");
    setSent(null);
  }, [prompt.requestId]);

  function respond(approved: boolean, dontAskAgain = false) {
    if (sent) return;
    setSent(!approved ? "decline" : dontAskAgain ? "always" : "approve");
    if (dontAskAgain) onRespond(true, true);
    else onRespond(approved);
  }

  const offered = prompt.dontAskAgainOffered;
  const alwaysLeads = offered && !prompt.destructive;
  const approveButton = (
    <button
      key="approve"
      type="button"
      onClick={() => respond(true)}
      disabled={sent !== null}
      style={chatButtonStyle(alwaysLeads ? "ghost" : "primary", {
        small: true,
        disabled: sent !== null,
      })}
    >
      {sent === "approve" ? TOOL_CONFIRM_SENDING_LABEL : TOOL_CONFIRM_APPROVE_LABEL}
    </button>
  );
  const alwaysButton = offered ? (
    <button
      key="always"
      type="button"
      data-testid="tool-confirm-dont-ask-again"
      aria-describedby={hintId}
      onClick={() => respond(true, true)}
      disabled={sent !== null}
      style={chatButtonStyle(alwaysLeads ? "primary" : "ghost", {
        small: true,
        disabled: sent !== null,
      })}
    >
      {sent === "always" ? TOOL_CONFIRM_SENDING_LABEL : TOOL_CONFIRM_DONT_ASK_AGAIN_LABEL}
    </button>
  ) : null;

  return (
    <fieldset
      data-testid="tool-confirm-prompt"
      {...{ [QUESTION_CARD_ATTR]: "" }}
      // Decision 2026-12-06: the screen focuses this container, not a button.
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
        {TOOL_CONFIRM_HEADING}
      </legend>
      <span aria-live="polite" role="status" style={visuallyHiddenStyle}>
        {announcement}
      </span>
      <div style={{ overflowWrap: "anywhere" }}>
        <strong>{prompt.tool}</strong> on {prompt.server}
      </div>
      <div style={{ fontSize: 12, color: "var(--color-text-secondary)", marginTop: 2 }}>
        {TOOL_CONFIRM_SUBTEXT}
      </div>

      {(prompt.arguments.length > 0 || prompt.moreArguments > 0) && (
        <dl
          style={{
            display: "grid",
            gridTemplateColumns: "max-content minmax(0, 1fr)",
            gap: "2px 12px",
            margin: "8px 0 0",
            fontSize: 12,
          }}
        >
          {prompt.arguments.map((arg, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: names can repeat in a hostile payload
            <div key={`${i}-${arg.name}`} style={{ display: "contents" }}>
              <dt style={{ color: "var(--color-text-secondary)", overflowWrap: "anywhere" }}>
                {arg.name}
              </dt>
              <dd style={{ margin: 0, overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}>
                {toolConfirmValue(arg.value, arg.truncated)}
              </dd>
            </div>
          ))}
        </dl>
      )}
      {prompt.moreArguments > 0 && (
        <div style={{ fontSize: 12, color: "var(--color-text-secondary)", marginTop: 4 }}>
          {toolConfirmMoreText(prompt.moreArguments)}
        </div>
      )}

      <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 10 }}>
        {alwaysLeads ? alwaysButton : approveButton}
        {alwaysLeads ? approveButton : alwaysButton}
        <button
          type="button"
          onClick={() => respond(false)}
          disabled={sent !== null}
          style={chatButtonStyle("ghost", { small: true, disabled: sent !== null })}
        >
          {sent === "decline" ? TOOL_CONFIRM_SENDING_LABEL : TOOL_CONFIRM_DECLINE_LABEL}
        </button>
      </div>
      <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 8 }}>
        {TOOL_CONFIRM_HINT}
        {offered && <span id={hintId}> {TOOL_CONFIRM_DONT_ASK_AGAIN_HINT}</span>}
      </div>
    </fieldset>
  );
}
