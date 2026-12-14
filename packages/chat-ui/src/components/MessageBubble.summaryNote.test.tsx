/**
 * The summarised line sits between the prompt that first
 * summarised the conversation and its answer, in the real MessageBubble: only
 * for the flagged turn, only when the shell can read the summary.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "and what about the budget?",
    traceEvents: [],
    responseText: "The budget is ten thousand.",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function renderBubble(t: Turn, onLoadSummary?: () => Promise<string>) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onLoadSummary={onLoadSummary}
    />
  );
}

describe("MessageBubble - the summarised line", () => {
  it("draws the line after the prompt and before the answer, with a working toggle", async () => {
    renderBubble(turn({ summaryNote: true }), vi.fn().mockResolvedValue("the summary"));
    const note = screen.getByTestId("summary-note");
    const prompt = screen.getByText("and what about the budget?");
    const answer = screen.getByText("The budget is ten thousand.");
    expect(prompt.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(note.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Show summary" }));
    expect(await screen.findByText("the summary")).toBeInTheDocument();
  });

  it("draws nothing for a turn that is not the flagged one", () => {
    renderBubble(turn(), vi.fn());
    expect(screen.queryByTestId("summary-note")).not.toBeInTheDocument();
  });

  it("draws nothing when the shell cannot read the summary", () => {
    renderBubble(turn({ summaryNote: true }));
    expect(screen.queryByTestId("summary-note")).not.toBeInTheDocument();
  });
});
