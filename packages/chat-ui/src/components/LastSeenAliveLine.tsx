import type { LastSeenAlive } from "@collhive/chat-core";
import { lastSeenAliveNote, useLastSeenAge } from "@collhive/chat-core";
import type React from "react";

interface Props {
  alive: LastSeenAlive;
}

const visuallyHiddenStyle: React.CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

/**
 * A reloaded prompt's turn running elsewhere: "Still working
 * on another device or tab — last seen alive 20 s ago", or, once its
 * heartbeat went stale, "This answer stopped — last seen alive 14 min ago".
 * The age ticks once a second and is hidden from assistive tech; a visually
 * hidden twin in the polite live region carries only the state, so it is
 * announced once per change — the pattern of `RecoveryLine`. One stable
 * tree for both states, so the flip is a text change the region announces.
 */
export default function LastSeenAliveLine({ alive }: Props) {
  const ageMs = useLastSeenAge(alive);
  const note = lastSeenAliveNote(alive, ageMs);
  return (
    <div
      data-testid="last-seen-alive"
      aria-live="polite"
      style={{
        position: "relative",
        color: note.running ? "var(--color-text-secondary)" : "var(--color-error)",
        fontStyle: note.running ? "italic" : "normal",
      }}
    >
      <span data-testid="last-seen-alive-text" aria-hidden="true">
        {note.text}
      </span>
      <span data-testid="last-seen-alive-announce" style={visuallyHiddenStyle}>
        {note.announce}
      </span>
    </div>
  );
}
