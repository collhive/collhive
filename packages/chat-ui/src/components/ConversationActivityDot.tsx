import { ACTIVITY_LABELS, aggregateActivityLabel } from "@collhive/chat-core";
import type { ConversationActivity } from "@collhive/types";

interface Props {
  activity: ConversationActivity;
  /** A persona's aggregate: how many of its conversations are in
   * this state. The label then reads "Working — 2 conversations". */
  count?: number;
  id?: string;
}

/**
 * A sidebar row's dot (UX.md "Sidebar dots"): the state of
 * the conversation's latest turn, per user and on every device. Colours and the
 * pulse live in chat.css (`.chat-activity-dot`, tokens only; the pulse is still
 * under `prefers-reduced-motion`). It is an image with a text label, never a
 * colour alone.
 */
export default function ConversationActivityDot({ activity, count, id }: Props) {
  const label =
    count === undefined ? ACTIVITY_LABELS[activity] : aggregateActivityLabel(activity, count);
  return (
    <span
      id={id}
      role="img"
      aria-label={label}
      title={label}
      className="chat-activity-dot"
      data-activity={activity}
    />
  );
}
