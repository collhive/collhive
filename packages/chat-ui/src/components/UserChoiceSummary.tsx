import type { UserChoiceCard } from "@collhive/chat-core";
import { secretTargetLine, userChoiceSummary } from "@collhive/chat-core";

interface Props {
  card: UserChoiceCard;
}

/**
 * An answered (or skipped) `ask_user` question, collapsed to one
 * line above the answer: the question the assistant asked, then "You chose: …"
 * or "No answer, skipped". Plain text only. Stored with the answer message, so a
 * reload shows it again.
 */
export default function UserChoiceSummary({ card }: Props) {
  return (
    <div
      data-testid="user-choice-summary"
      style={{
        margin: "0 0 8px",
        padding: "6px 10px",
        border: "1px solid var(--color-border-dark)",
        fontSize: 12,
        lineHeight: 1.45,
        color: "var(--color-text-secondary)",
        overflowWrap: "anywhere",
      }}
    >
      <div>{card.question}</div>
      {card.secret && card.outcome === "answered" && (
        <div data-testid="user-choice-secret-target">{secretTargetLine(card.secret)}</div>
      )}
      <div
        style={{
          color: card.outcome === "answered" ? "var(--color-text-primary)" : undefined,
          fontWeight: 600,
          fontStyle: card.outcome === "answered" ? "normal" : "italic",
        }}
      >
        {userChoiceSummary(card)}
      </div>
    </div>
  );
}
