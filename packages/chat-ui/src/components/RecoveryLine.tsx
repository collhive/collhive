import type { Turn } from "@collhive/chat-core";
import { recoveryNote, useCountdown } from "@collhive/chat-core";
import type React from "react";

interface Props {
  turn: Turn;
  /**
   * The turn's details are shown (Detailed view, or the debug view): the
   * line names the model and the retry's numbers.
   */
  detailsShown: boolean;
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
 * The model's automatic recovery — whatever the
 * Detailed view setting; a quiet note once the turn has ended. While a
 * retry's wait runs, the visible text counts down once a second ("Model
 * busy — retrying in 1 min 20 s") but is hidden from assistive tech; a
 * visually hidden twin carries the text that is announced, which changes
 * only when a new retry starts — so the polite live region never reads the
 * countdown every second.
 */
export default function RecoveryLine({ turn, detailsShown }: Props) {
  const remainingMs = useCountdown(
    turn.status === "pending" && !turn.retryWait?.ended ? turn.retryWait?.deadline : undefined
  );
  const note = recoveryNote(turn, { detailsShown, remainingMs });
  if (!note) return null;
  return (
    <div
      data-testid="recovery-line"
      aria-live="polite"
      style={{
        position: "relative",
        fontSize: note.live ? 12 : 11,
        color: "var(--color-text-secondary)",
        fontStyle: "italic",
        marginTop: note.live && !turn.responseText ? 4 : 0,
        marginBottom: note.live ? 0 : 6,
      }}
    >
      {/* One stable tree for the whole wait — even once the countdown
          ends — so the live region's announced text never changes under it. */}
      {!(note.live && turn.retryWait) ? (
        note.text
      ) : (
        <>
          <span data-testid="recovery-countdown" aria-hidden="true">
            {note.text}
          </span>
          <span data-testid="recovery-announce" style={visuallyHiddenStyle}>
            {note.announce}
          </span>
        </>
      )}
    </div>
  );
}
