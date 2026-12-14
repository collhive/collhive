/**
 * The regenerating note in the real MessageBubble:
 * "↻ Connection dropped — regenerating the answer (backup model)…" in place
 * of the discarded partial text, then "Regenerated after a dropped
 * connection" above the answer; a failed regeneration shows the error
 * line and ↻ Retry, with no stale note.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const PARTIAL = "Here's a summary of your items: you hold five items, all in one list — Gam";
const ANSWER = "Here's an overview of your items: Alpha, Beta, Gamma.";

function turn(overrides: Partial<Turn>): Turn {
  return {
    id: "turn-1",
    userText: "what items do I have?",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function renderBubble(t: Turn, onRetry?: () => void) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onRetry={onRetry}
    />
  );
}

const note = () => screen.getByTestId("regeneration-line");

describe("MessageBubble — regenerating a dropped answer", () => {
  it.each([
    ["backup", "↻ Connection dropped — regenerating the answer (backup model)…"],
    ["same", "↻ Connection dropped — regenerating the answer (same model)…"],
  ] as const)("a dropped connection, %s model: the live note in place of the text", (model, copy) => {
    renderBubble(turn({ regenerating: model, regenerationReason: "connection_dropped" }));
    expect(note()).toHaveTextContent(copy);
    expect(note()).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByText("Acme Assistant is working…")).toBeNull();
  });

  it.each(["backup", "same"] as const)("a model error, %s model: its own copy", (model) => {
    renderBubble(turn({ regenerating: model, regenerationReason: "model_error" }));
    expect(note()).toHaveTextContent("↻ The model failed mid-answer — regenerating…");
  });

  it("the turn's states across a reset: partial text, then the live note alone, then the regenerated answer under a quiet note", () => {
    // The engine's reset (chat-core's stream_reset test) empties
    // `responseText`; here the bubble renders each state the engine hands
    // it, as the same component instance.
    const bubbleFor = (t: Turn) => (
      <MessageBubble
        turn={t}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    const { rerender } = render(bubbleFor(turn({ responseText: PARTIAL })));
    expect(screen.getByTestId("assistant-bubble")).toHaveTextContent(PARTIAL);
    expect(screen.queryByTestId("regeneration-line")).toBeNull();

    rerender(bubbleFor(turn({ regenerating: "backup", regenerationReason: "connection_dropped" })));
    expect(screen.getByTestId("assistant-bubble").textContent).not.toContain(PARTIAL);
    expect(note()).toHaveTextContent(
      "↻ Connection dropped — regenerating the answer (backup model)…"
    );

    rerender(
      bubbleFor(
        turn({
          regenerating: "backup",
          regenerationReason: "connection_dropped",
          responseText: ANSWER,
        })
      )
    );
    const bubble = screen.getByTestId("assistant-bubble");
    expect(bubble).toHaveTextContent(ANSWER);
    expect(bubble.textContent).not.toContain(PARTIAL);
    expect(note()).toHaveTextContent("Regenerated after a dropped connection");
  });

  it("keeps a quiet note after the answer", () => {
    const { rerender } = renderBubble(
      turn({
        status: "done",
        responseText: ANSWER,
        regenerating: "backup",
        regenerationReason: "connection_dropped",
      })
    );
    expect(note()).toHaveTextContent("Regenerated after a dropped connection");
    rerender(
      <MessageBubble
        turn={turn({
          status: "done",
          responseText: ANSWER,
          regenerating: "same",
          regenerationReason: "model_error",
        })}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    expect(note()).toHaveTextContent("Regenerated after a model error");
  });

  it("a failed regeneration (answer_interrupted) shows the error and ↻ Retry, no note", () => {
    renderBubble(
      turn({
        status: "error",
        responseText: "Here's an overview of your acc",
        errorDetail: "The answer was interrupted and could not be written again. Please try again.",
        regenerating: "backup",
        regenerationReason: "connection_dropped",
        retryable: true,
        userMessageId: "msg-1",
        wroteTools: [],
      }),
      vi.fn()
    );
    expect(screen.getByText(/The answer was interrupted/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByTestId("regeneration-line")).toBeNull();
  });

  it("no regeneration, no note", () => {
    renderBubble(turn({ status: "done", responseText: ANSWER }));
    expect(screen.queryByTestId("regeneration-line")).toBeNull();
  });
});
