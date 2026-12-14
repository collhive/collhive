import type { ConversationActivity } from "@collhive/types";
import { Clock } from "lucide-react";
import ConversationActivityDot from "./ConversationActivityDot";

/**
 * The "Run log" row under an automation on the persona card: the
 * automation's read-only monitoring conversation, which used to be a stray row
 * of Recent conversations. It sits after the automation's result threads, is
 * outside their 3-row cap, shows the conversation's activity dot (when the
 * conversation is loaded) and is shown selected while it is the open
 * conversation, like a result thread.
 */
interface Props {
  automationName: string;
  selected: boolean;
  activity?: ConversationActivity | null;
  onOpen: () => void;
}

export default function WorkforceRunLogRow({ automationName, selected, activity, onOpen }: Props) {
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-current={selected ? "true" : undefined}
      aria-label={`Open the run log of ${automationName}`}
      data-testid="automation-run-log-row"
      data-selected={selected ? "true" : undefined}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        minHeight: 20,
        padding: "0 4px 0 18px",
        background: selected
          ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
          : "none",
        border: "none",
        borderLeft: selected ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
        cursor: "pointer",
        textAlign: "left",
        fontFamily: "inherit",
        fontSize: 11,
        color: selected ? "var(--color-accent-text)" : "var(--color-text-primary)",
      }}
    >
      {activity != null && <ConversationActivityDot activity={activity} />}
      <Clock size={10} aria-hidden="true" style={{ flexShrink: 0 }} />
      <span style={{ flex: 1, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
        Run log
      </span>
    </button>
  );
}
