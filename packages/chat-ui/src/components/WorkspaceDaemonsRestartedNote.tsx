import { WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT } from "@collhive/chat-core";

/**
 * The quiet line under a turn the employee stopped while a call ran in a workspace sandbox with
 * background processes: the runner restarted them, so their state is gone. One secondary line, no
 * controls. Shown on a reload too (the server keeps it with the turn's stop).
 */
export default function WorkspaceDaemonsRestartedNote() {
  return (
    <div
      data-testid="workspace-daemons-restarted-note"
      style={{
        marginTop: 6,
        fontSize: 11,
        fontStyle: "italic",
        color: "var(--color-text-secondary)",
      }}
    >
      {WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT}
    </div>
  );
}
