import type { InvokedSkill } from "@collhive/chat-core";
import type { PromptHistoryItem } from "@collhive/types";

/** One row of the prompt-history list. */
interface Props {
  item: PromptHistoryItem;
  id: string;
  active: boolean;
  separated: boolean;
  /** The skill chip a pick would restore; null = plain text. */
  skill: InvokedSkill | null;
  onPick: () => void;
  onHover: () => void;
}

export default function PromptHistoryRow({
  item,
  id,
  active,
  separated,
  skill,
  onPick,
  onHover,
}: Props) {
  return (
    <div
      id={id}
      role="option"
      aria-selected={active}
      tabIndex={-1}
      data-testid="prompt-history-row"
      onMouseDown={(e) => {
        // Keep focus in the search field — the pick happens on mouse down.
        e.preventDefault();
        onPick();
      }}
      onMouseEnter={onHover}
      style={{
        padding: "8px 12px 8px 10px",
        cursor: "pointer",
        background: active
          ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
          : "transparent",
        borderTop: separated ? "1px solid var(--color-border-dark)" : "none",
        borderLeft: active ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
      }}
    >
      <div
        style={{
          fontSize: 12.5,
          color: "var(--color-text-primary)",
          display: "-webkit-box",
          WebkitLineClamp: 2,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
        }}
      >
        {item.text}
      </div>
      {skill && (
        <div style={{ color: "var(--color-accent-text)", fontSize: 10, marginTop: 2 }}>
          Skill: {skill.displayName}
        </div>
      )}
    </div>
  );
}
