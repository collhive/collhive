/**
 * MessageBubble must not render an empty
 * user bubble for a turn with no user content (a delivery thread's own
 * delivered message — see `hydrateTurns`'s own docstring comment in
 * `useChatEngine.ts`). Same sociable, no-mock harness as
 * `MessageBubble.consultPersona.test.tsx`.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function baseTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "",
    traceEvents: [],
    responseText: "Daily digest — 24 Aug",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function renderBubble(turn: Turn) {
  return render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble — no user bubble for a delivery-only turn", () => {
  it("renders no user bubble when userText is empty and there are no attachments", () => {
    const { container } = renderBubble(baseTurn());
    // The assistant bubble still renders with the delivered content.
    expect(screen.getByTestId("assistant-bubble").textContent).toContain("Daily digest — 24 Aug");
    // No empty gold user-bubble div — its distinctive border-radius is the
    // stable marker (the real-inline-style assertion convention
    // the former DeliveryRow test used rather than a brittle snapshot).
    const userBubbleDivs = container.querySelectorAll(
      '[style*="border-radius: 16px 16px 4px 16px"]'
    );
    expect(userBubbleDivs.length).toBe(0);
  });

  it("still renders the user bubble when userText is non-empty", () => {
    renderBubble(baseTurn({ userText: "Which of these has an open support ticket?" }));
    expect(screen.getByText("Which of these has an open support ticket?")).toBeTruthy();
  });

  it("still renders the user bubble when there are attachments but empty userText", () => {
    const { container } = renderBubble(
      baseTurn({
        userText: "",
        userAttachments: [{ data: "abc123", media_type: "image/png" }],
      })
    );
    expect(container.querySelector("img")).toBeTruthy();
  });
});
