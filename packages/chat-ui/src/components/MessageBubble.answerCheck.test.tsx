/**
 * The Answer check button in the real MessageBubble: drawn under a stored, finished answer that
 * the server says offers a check, and nowhere else.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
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
    messageId: "m1",
    answerCheck: { state: "available", issues: [] },
    ...over,
  };
}

function renderBubble(t: Turn, withHandlers = true) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onCheckAnswer={withHandlers ? vi.fn() : undefined}
      onReadAnswerCheck={withHandlers ? vi.fn().mockResolvedValue(null) : undefined}
    />
  );
}

describe("MessageBubble - Answer check", () => {
  it("offers the check under a finished answer", () => {
    renderBubble(turn());
    expect(screen.getByRole("button", { name: "Check this answer" })).toBeTruthy();
  });

  it("offers none when the server says the answer has none", () => {
    renderBubble(turn({ answerCheck: null }));
    expect(screen.queryByTestId("answer-check")).toBeNull();
  });

  it("offers none under a clarifying question, an automation message or an unfinished answer", () => {
    for (const over of [
      { isClarification: true },
      { automationRunId: "run-1" },
      { status: "pending" as const },
      { messageId: null },
    ]) {
      const { unmount } = renderBubble(turn(over));
      expect(screen.queryByTestId("answer-check")).toBeNull();
      unmount();
    }
  });

  it("offers none where the screen gives no handlers", () => {
    renderBubble(turn(), false);
    expect(screen.queryByTestId("answer-check")).toBeNull();
  });

  it("marks the answer text so a quote can be found in it", () => {
    const { container } = renderBubble(turn());
    expect(container.querySelector('[data-answer-text="m1"]')).not.toBeNull();
  });
});
