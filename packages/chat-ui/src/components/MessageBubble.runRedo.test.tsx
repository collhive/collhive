/**
 * Continue / ↻ Retry under a failed automation run's message in its delivery
 * thread, in the real MessageBubble. Which turn gets
 * the handlers is ChatScreen's job; the server's `runRetry` decides what shows.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function failureTurn(runRetry: Turn["runRetry"]): Turn {
  return {
    id: "history-1",
    userText: "",
    traceEvents: [],
    responseText: '⚠️ Automation "Digest" could not complete.',
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    automationRunId: "run-1",
    runRetry,
  };
}

const OFFER = {
  automationId: "auto-1",
  runId: "run-1",
  canRetry: true,
  canContinue: true,
  wroteTools: [] as string[],
};

function renderBubble(turn: Turn, props: Record<string, unknown> = {}) {
  const onRunRetry = vi.fn();
  const onRunContinue = vi.fn();
  render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onRunRetry={onRunRetry}
      onRunContinue={onRunContinue}
      {...props}
    />
  );
  return { onRunRetry, onRunContinue };
}

describe("MessageBubble — failed run's Retry / Continue", () => {
  it("shows both under the failure message and fires the run callbacks", async () => {
    const { onRunRetry, onRunContinue } = renderBubble(failureTurn(OFFER));
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onRunContinue).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRunRetry).toHaveBeenCalledTimes(1);
  });

  it("Retry alone when Continue is not offered (edited since, no tool call)", () => {
    renderBubble(failureTurn({ ...OFFER, canContinue: false }));
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("asks first when the run already wrote", async () => {
    const { onRunRetry } = renderBubble(failureTurn({ ...OFFER, wroteTools: ["chat delivery"] }));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain("This run already ran");
    expect(onRunRetry).not.toHaveBeenCalled();
  });

  it("shows nothing on a message without runRetry, or without the callbacks", () => {
    renderBubble(failureTurn(undefined));
    expect(screen.queryByTestId("run-redo-controls")).toBeNull();
  });

  it("is disabled while a Retry / Continue is going, and shows a refusal", () => {
    renderBubble(failureTurn(OFFER), {
      runRedoDisabled: true,
      runRedoError: "The automation was edited since this run, so it can only be retried.",
    });
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled();
    expect(screen.getByRole("alert").textContent).toContain("edited since this run");
  });
});
