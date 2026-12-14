/**
 * The note under an answer cut off by the model's output limit,
 * with Continue and ↻ Retry, in the real MessageBubble (and CutOffNote,
 * RetryControl) against hand-built `Turn` fixtures. Which turn gets the
 * controls (the latest) is ChatScreen's job — see ChatScreen.cutOff.test.tsx.
 */
import { CUT_OFF_NOTE, type Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function cutOffTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Summarise the report",
    traceEvents: [],
    responseText: "The report covers revenue, costs and",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    userMessageId: "msg-1",
    messageId: "msg-2",
    cutOff: true,
    retryable: true,
    wroteTools: [],
    ...overrides,
  };
}

function renderBubble(
  turn: Turn,
  props: { onRetry?: () => void; onContinue?: () => void; retryDisabled?: boolean } = {}
) {
  return render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      {...props}
    />
  );
}

describe("MessageBubble — a cut-off answer", () => {
  it("keeps the partial text and shows the note with Continue and Retry", async () => {
    const onContinue = vi.fn();
    const onRetry = vi.fn();
    renderBubble(cutOffTurn(), { onContinue, onRetry });

    expect(screen.getByText("The report covers revenue, costs and")).toBeTruthy();
    expect(screen.getByTestId("cut-off-note").textContent).toContain(
      "This answer was cut off — the model reached its length limit."
    );
    expect(CUT_OFF_NOTE).toBe("This answer was cut off — the model reached its length limit.");

    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onContinue).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("is a polite live region, so a streamed answer that ends cut off is announced", () => {
    renderBubble(cutOffTurn(), { onContinue: vi.fn(), onRetry: vi.fn() });
    const note = screen.getByText(CUT_OFF_NOTE);
    expect(note.getAttribute("aria-live")).toBe("polite");
  });

  it("shows the note alone on an older answer: no controls without the handlers", () => {
    renderBubble(cutOffTurn());
    expect(screen.getByText(CUT_OFF_NOTE)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("disables both controls while a turn is pending", async () => {
    const onContinue = vi.fn();
    renderBubble(cutOffTurn(), { onContinue, onRetry: vi.fn(), retryDisabled: true });
    const button = screen.getByRole("button", { name: "Continue" });
    expect(button).toBeDisabled();
    await userEvent.click(button);
    expect(onContinue).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled();
  });

  it("Retry asks first when the turn already ran a write (the confirm)", async () => {
    const onRetry = vi.fn();
    renderBubble(cutOffTurn({ wroteTools: ["create_order (Inventory)"] }), {
      onContinue: vi.fn(),
      onRetry,
    });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).not.toHaveBeenCalled();
    expect(screen.getByTestId("retry-confirm").textContent).toContain("create_order (Inventory)");
  });

  it("shows why the last Continue failed, keeping the controls", () => {
    renderBubble(cutOffTurn({ continueError: "The model is temporarily unavailable." }), {
      onContinue: vi.fn(),
      onRetry: vi.fn(),
    });
    expect(screen.getByRole("alert").textContent).toBe("The model is temporarily unavailable.");
    expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
  });

  it("shows no note on a whole answer, nor while a Continue streams", () => {
    const { rerender } = renderBubble(cutOffTurn({ cutOff: undefined }));
    expect(screen.queryByTestId("cut-off-note")).toBeNull();
    rerender(
      <MessageBubble
        turn={cutOffTurn({ status: "pending", continuing: { base: "x" } })}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    expect(screen.queryByTestId("cut-off-note")).toBeNull();
  });
});
