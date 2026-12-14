import { UNREADABLE_NOTE_TEXT } from "@collhive/chat-core";

/**
 * The quiet line in place of a stored message the server could not decrypt
 *one secondary line in the bubble, no controls. The server flags
 * the message (`MessageOut.unreadable`, empty content); it is never real text.
 */
export default function UnreadableNote() {
  return (
    <div
      data-testid="unreadable-note"
      style={{
        fontSize: 12,
        fontStyle: "italic",
        color: "var(--color-text-secondary)",
      }}
    >
      {UNREADABLE_NOTE_TEXT}
    </div>
  );
}
