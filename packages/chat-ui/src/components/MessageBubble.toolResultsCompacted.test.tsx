/**
 * The quiet line under an answer whose run compacted earlier tool
 * results, in the real MessageBubble against hand-built `Turn` fixtures: one
 * secondary line in the standard view, nothing when the flag is absent, and no
 * controls.
 */
import { TOOL_RESULTS_COMPACTED_NOTE_TEXT, type Turn } from "@collhive/chat-core";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [],
    responseText: "The answer.",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...over,
  };
}

function renderBubble(t: Turn, detailedView = false) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={detailedView}
      appDisplayName="CollHive"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble - compacted tool results note", () => {
  it("reads exactly as decided", () => {
    expect(TOOL_RESULTS_COMPACTED_NOTE_TEXT).toBe(
      "Some earlier tool results were compacted to make room."
    );
  });

  it("shows one quiet line under the answer in the standard view", () => {
    renderBubble(turn({ toolResultsCompacted: true }));
    const note = screen.getByTestId("tool-results-compacted-note");
    expect(note.textContent).toBe("Some earlier tool results were compacted to make room.");
    expect(screen.getAllByText(/compacted to make room/)).toHaveLength(1);
    expect(within(note).queryByRole("button")).toBeNull();
    // After the answer text, not before it.
    expect(
      screen.getByText("The answer.").compareDocumentPosition(note) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });

  it("shows nothing when the answer's run compacted nothing", () => {
    renderBubble(turn());
    expect(screen.queryByTestId("tool-results-compacted-note")).toBeNull();
  });

  it("shows nothing while the turn is still running", () => {
    renderBubble(turn({ status: "pending", toolResultsCompacted: true }));
    expect(screen.queryByTestId("tool-results-compacted-note")).toBeNull();
  });
});
