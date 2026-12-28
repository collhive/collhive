/**
 * The quiet line under a turn the employee stopped while a workspace's background processes
 * were restarted, in the real MessageBubble against hand-built `Turn` fixtures: one secondary
 * line on a stopped turn, on a stopped answer, never on a turn that was not stopped.
 */
import { type Turn, WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT } from "@collhive/chat-core";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [],
    responseText: "",
    errorDetail: "You stopped this turn.",
    status: "error",
    stopped: true,
    persona: null,
    consentState: null,
    credentialState: null,
    ...over,
  };
}

function renderBubble(t: Turn) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="CollHive"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble - workspace background processes restarted note", () => {
  it("reads exactly as decided", () => {
    expect(WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT).toBe(
      "Workspace background processes were restarted."
    );
  });

  it("shows one quiet line under a stopped turn, with no controls", () => {
    renderBubble(turn({ workspaceDaemonsRestarted: true }));
    const note = screen.getByTestId("workspace-daemons-restarted-note");
    expect(note.textContent).toBe("Workspace background processes were restarted.");
    expect(within(note).queryByRole("button")).toBeNull();
    expect(
      screen.getByTestId("stopped-turn-note").compareDocumentPosition(note) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });

  it("shows it under a stopped answer too", () => {
    renderBubble(
      turn({
        status: "done",
        stopped: undefined,
        errorDetail: null,
        responseText: "Half an answer",
        cutOff: true,
        cutOffReason: "stopped",
        workspaceDaemonsRestarted: true,
      })
    );
    expect(screen.getByTestId("workspace-daemons-restarted-note")).toBeInTheDocument();
  });

  it("shows nothing when the stop restarted none, or the turn was not stopped", () => {
    renderBubble(turn());
    expect(screen.queryByTestId("workspace-daemons-restarted-note")).toBeNull();
  });

  it("never shows on a turn that was not stopped, whatever the flag", () => {
    renderBubble(
      turn({
        status: "done",
        stopped: undefined,
        errorDetail: null,
        responseText: "Done.",
        workspaceDaemonsRestarted: true,
      })
    );
    expect(screen.queryByTestId("workspace-daemons-restarted-note")).toBeNull();
  });
});
