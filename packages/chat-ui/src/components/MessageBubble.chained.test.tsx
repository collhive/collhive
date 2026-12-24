/**
 * A later persona's step of a chained turn, in the real MessageBubble: its own bubble under the
 * same prompt, so the employee's message is drawn once (with the first persona's answer), and the
 * running step shows the "Choosing the next persona…" line.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "plan the launch and cost it",
    traceEvents: [],
    responseText: "The plan",
    errorDetail: null,
    status: "done",
    persona: { name: "Planner", iconUrl: null, description: null },
    consentState: null,
    credentialState: null,
    userMessageId: "msg-1",
    ...overrides,
  };
}

function renderBubble(t: Turn) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble — a chained step", () => {
  it("draws the prompt with the first answer only", () => {
    const first = renderBubble(turn());
    expect(screen.getByText("plan the launch and cost it")).toBeTruthy();
    first.unmount();
    renderBubble(
      turn({
        id: "turn-2",
        chainStep: 1,
        responseText: "The costs",
        persona: { name: "Analyst", iconUrl: null, description: null },
      })
    );
    expect(screen.queryByText("plan the launch and cost it")).toBeNull();
    expect(screen.getByText("The costs")).toBeTruthy();
    expect(screen.getByText("Analyst")).toBeTruthy();
  });

  it("shows the routing line while the next persona is chosen", () => {
    renderBubble(
      turn({
        id: "turn-2",
        chainStep: 1,
        status: "pending",
        responseText: "",
        persona: null,
        progress: { kind: "routing_next" },
      })
    );
    expect(screen.getByText("Choosing the next persona…")).toBeTruthy();
  });
});
