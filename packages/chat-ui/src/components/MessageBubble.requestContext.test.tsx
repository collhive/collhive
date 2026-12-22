/**
 * The DEBUG "Context sent" blocks in the real MessageBubble: the call that wrote the answer is
 * marked only when the turn ended with an answer.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function event(sequence: number, final: boolean) {
  return {
    event_type: "llm_request_payload",
    sequence,
    actor: "subagent",
    payload: { agent_purpose: "tool_loop", model_display_name: "M", final_answer: final },
  };
}

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [event(1, true), event(2, true)],
    responseText: "The answer.",
    errorDetail: null,
    status: "done",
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
      debugView
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

describe("MessageBubble - context sent", () => {
  it("marks only the newest answer-writing call of an answered turn", () => {
    renderBubble(turn());
    expect(screen.getAllByTestId("request-context")).toHaveLength(2);
    expect(screen.getAllByTestId("request-final-answer")).toHaveLength(1);
  });

  it("marks none when the turn errored or was stopped", () => {
    const { unmount } = renderBubble(turn({ status: "error", errorDetail: "boom" }));
    expect(screen.queryByTestId("request-final-answer")).toBeNull();
    unmount();
    renderBubble(turn({ stopped: true }));
    expect(screen.queryByTestId("request-final-answer")).toBeNull();
  });
});
