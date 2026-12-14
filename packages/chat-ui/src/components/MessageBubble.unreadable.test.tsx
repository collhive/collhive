/**
 * A stored message the server could not decrypt is drawn as one
 * quiet "This message can't be read." line in its bubble, in the real
 * MessageBubble against hand-built `Turn` fixtures.
 */
import { type Turn, UNREADABLE_NOTE_TEXT } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Summarise the report",
    traceEvents: [],
    responseText: "The report covers revenue.",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function renderBubble(t: Turn, extra: { onContinue?: () => void; onRetry?: () => void } = {}) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      {...extra}
    />
  );
}

describe("MessageBubble - an unreadable message", () => {
  it("says so in place of an unreadable answer", () => {
    renderBubble(turn({ responseText: "", responseUnreadable: true }));
    expect(screen.getByTestId("unreadable-note").textContent).toBe(UNREADABLE_NOTE_TEXT);
    expect(UNREADABLE_NOTE_TEXT).toBe("This message can't be read.");
    expect(screen.getByText("Summarise the report")).toBeTruthy();
  });

  it("says so in place of an unreadable prompt and still shows the answer", () => {
    renderBubble(turn({ userText: "", userUnreadable: true }));
    expect(screen.getByTestId("unreadable-note").textContent).toBe(UNREADABLE_NOTE_TEXT);
    expect(screen.getByText("The report covers revenue.")).toBeTruthy();
  });

  it("shows no note for a readable turn", () => {
    renderBubble(turn());
    expect(screen.queryByTestId("unreadable-note")).toBeNull();
  });

  it("offers Retry but no Continue on an unreadable cut-off answer", () => {
    const onContinue = vi.fn();
    const onRetry = vi.fn();
    renderBubble(
      turn({
        responseText: "",
        responseUnreadable: true,
        cutOff: true,
        cutOffReason: "length",
        retryable: true,
        wroteTools: [],
        userMessageId: "m-1",
        messageId: "m-2",
      }),
      { onContinue, onRetry }
    );
    expect(screen.getByTestId("unreadable-note")).toBeTruthy();
    expect(screen.queryByText(/Continue/)).toBeNull();
    expect(screen.getByText(/Retry/)).toBeTruthy();
    // No "cut off" claim above an answer that cannot be read.
    expect(screen.queryByText(/cut off/)).toBeNull();
  });
});
