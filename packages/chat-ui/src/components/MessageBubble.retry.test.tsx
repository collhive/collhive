/**
 * ↻ Retry, its inline write confirm, and the recovery
 * line, in the real MessageBubble (and RetryControl) against hand-built
 * `Turn` fixtures. Which turn gets `onRetry` (the latest, retryable one) is
 * ChatScreen's job — see ChatScreen.retry.test.tsx.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function failedTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Bill Meridian for October",
    traceEvents: [],
    responseText: "",
    errorDetail: "The AI model is temporarily unavailable.",
    status: "error",
    persona: null,
    consentState: null,
    credentialState: null,
    userMessageId: "msg-1",
    retryable: true,
    wroteTools: [],
    ...overrides,
  };
}

function renderBubble(
  turn: Turn,
  props: {
    onRetry?: () => void;
    retryDisabled?: boolean;
    detailedView?: boolean;
    debugView?: boolean;
  } = {}
) {
  return render(
    <MessageBubble
      turn={turn}
      detailedView={props.detailedView ?? false}
      debugView={props.debugView}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onRetry={props.onRetry}
      retryDisabled={props.retryDisabled}
    />
  );
}

describe("MessageBubble — ↻ Retry", () => {
  it("retries at once when the turn wrote nothing", async () => {
    const onRetry = vi.fn();
    renderBubble(failedTurn(), { onRetry });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("renders no control without onRetry (not the latest turn, or not retryable)", () => {
    renderBubble(failedTurn());
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("is disabled while a turn is pending", async () => {
    const onRetry = vi.fn();
    renderBubble(failedTurn(), { onRetry, retryDisabled: true });
    const button = screen.getByRole("button", { name: "Retry" });
    expect(button).toBeDisabled();
    await userEvent.click(button);
    expect(onRetry).not.toHaveBeenCalled();
  });

  it("asks inline first when the turn already ran a write; Cancel sends nothing", async () => {
    const onRetry = vi.fn();
    renderBubble(failedTurn({ wroteTools: ["create_order (Inventory)"] }), { onRetry });

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).not.toHaveBeenCalled();
    const confirm = screen.getByTestId("retry-confirm");
    expect(confirm).toHaveTextContent(
      "This turn already ran create_order (Inventory) — retry anyway?"
    );
    expect(screen.queryByRole("dialog")).toBeNull(); // inline, not a modal

    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onRetry).not.toHaveBeenCalled();
    expect(screen.queryByTestId("retry-confirm")).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("retries after the inline confirm", async () => {
    const onRetry = vi.fn();
    renderBubble(failedTurn({ wroteTools: ["create_order (Inventory)"] }), { onRetry });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("offers Retry, with the write confirm, on the paused-with-writes line", async () => {
    const onRetry = vi.fn();
    renderBubble(
      failedTurn({
        status: "consent_declined",
        errorDetail: "Connected to Slack. Ask again to continue.",
        consentState: {
          type: "consent_declined",
          mcp_server_id: "srv-1",
          mcp_server_name: "Slack",
          reason: "initial",
          authorize_url: "",
        },
        retryable: undefined,
        wroteTools: ["create_order (Inventory)"],
      }),
      { onRetry }
    );
    expect(screen.getByText("Connected to Slack. Ask again to continue.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("draws no second user bubble for a retry attempt", () => {
    renderBubble(failedTurn({ id: "turn-2", status: "pending", errorDetail: null, isRetry: true }));
    expect(screen.queryByText("Bill Meridian for October")).toBeNull();
  });
});

describe("MessageBubble — the recovery line", () => {
  const pending = (recovery: Turn["recovery"]) =>
    failedTurn({ status: "pending", errorDetail: null, recovery });

  it("says the model is busy while it retries, with Detailed view off", () => {
    renderBubble(pending("retrying"));
    expect(screen.getByTestId("recovery-line")).toHaveTextContent("Model busy — retrying…");
  });

  it("says it switched to the backup model, with Detailed view off", () => {
    renderBubble(pending("fallback"));
    expect(screen.getByTestId("recovery-line")).toHaveTextContent("Switched to the backup model");
  });

  it("stays as a quiet note once the answer has arrived", () => {
    renderBubble(
      failedTurn({ status: "done", errorDetail: null, responseText: "Done.", recovery: "retrying" })
    );
    expect(screen.getByTestId("recovery-line")).toHaveTextContent("Model was busy — retried");
    expect(screen.getByText("Done.")).toBeInTheDocument();
  });

  it("shows nothing when the model never needed recovery", () => {
    renderBubble(pending(undefined));
    expect(screen.queryByTestId("recovery-line")).toBeNull();
  });
});

describe("MessageBubble — the recovery line names the backup under details", () => {
  const switched = (overrides: Partial<Turn> = {}) =>
    failedTurn({
      status: "pending",
      errorDetail: null,
      recovery: "fallback",
      recoveryModel: "Mistral Large",
      ...overrides,
    });

  it("names the backup with Detailed view on", () => {
    renderBubble(switched(), { detailedView: true });
    expect(screen.getByTestId("recovery-line").textContent).toBe(
      "Switched to the backup model (Mistral Large)"
    );
  });

  it("names it under the debug view too", () => {
    renderBubble(switched(), { debugView: true });
    expect(screen.getByTestId("recovery-line").textContent).toBe(
      "Switched to the backup model (Mistral Large)"
    );
  });

  it("stays generic with details off, even when the turn knows the name (a reload)", () => {
    renderBubble(switched());
    expect(screen.getByTestId("recovery-line").textContent).toBe("Switched to the backup model");
  });

  it("stays generic with details on when no name is known", () => {
    renderBubble(switched({ recoveryModel: undefined }), { detailedView: true });
    expect(screen.getByTestId("recovery-line").textContent).toBe("Switched to the backup model");
  });

  it("names no model on a retry line without a wait (a pre- frame)", () => {
    renderBubble(switched({ recovery: "retrying" }), { detailedView: true });
    expect(screen.getByTestId("recovery-line").textContent).toBe("Model busy — retrying…");
  });
});

describe("MessageBubble — reloaded turns", () => {
  it("asks a generic question when the server could not determine the writes", async () => {
    const onRetry = vi.fn();
    renderBubble(failedTurn({ wroteTools: null }), { onRetry });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).not.toHaveBeenCalled();
    expect(screen.getByTestId("retry-confirm")).toHaveTextContent(
      "This turn may already have run tools — retry anyway?"
    );
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("shows a neutral note for a prompt that may still be running elsewhere", () => {
    renderBubble(
      failedTurn({
        status: "done",
        errorDetail: null,
        retryable: undefined,
        stillRunning: true,
      })
    );
    expect(screen.getByText("Still working on this — reload to check.")).toBeInTheDocument();
    expect(screen.queryByText("No response.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});

describe("RetryControl — accessibility", () => {
  it("names the button Retry, with its line icon hidden from assistive tech", () => {
    renderBubble(failedTurn(), { onRetry: vi.fn() });
    const button = screen.getByRole("button", { name: "Retry" });
    // A lucide line icon, not a text glyph that can render as a missing box.
    expect(button.querySelector('svg[aria-hidden="true"]')).not.toBeNull();
  });

  it("moves focus into the confirm, and back to ↻ Retry on Cancel", async () => {
    renderBubble(failedTurn({ wroteTools: ["create_order (Inventory)"] }), { onRetry: vi.fn() });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    const confirm = screen.getByTestId("retry-confirm");
    // The confirm's first button — its Retry — has focus.
    expect(document.activeElement?.textContent).toBe("Retry");
    expect(confirm.contains(document.activeElement)).toBe(true);
    // The question is announced politely.
    expect(confirm.querySelector('[aria-live="polite"]')?.textContent).toContain("retry anyway?");

    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Retry" }));
  });

  it("hands focus to Cancel when a turn starts while the confirm is open (its Retry is disabled)", async () => {
    const turn = failedTurn({ wroteTools: ["create_order (Inventory)"] });
    const onRetry = vi.fn();
    const { rerender } = renderBubble(turn, { onRetry });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(document.activeElement?.textContent).toBe("Retry");

    rerender(
      <MessageBubble
        turn={turn}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
        onRetry={onRetry}
        retryDisabled
      />
    );
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" }));
  });

  it("announces the recovery line politely", () => {
    renderBubble(failedTurn({ status: "pending", errorDetail: null, recovery: "fallback" }));
    expect(screen.getByTestId("recovery-line").getAttribute("aria-live")).toBe("polite");
  });
});
