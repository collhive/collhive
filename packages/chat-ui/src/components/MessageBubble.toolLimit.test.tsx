/**
 * The soft tool-call limit's "Continue?" prompt, inline in the
 * real MessageBubble (and ToolLimitPrompt) against hand-built `Turn`
 * fixtures. The frame → `Turn.toolLimitPrompt` → reply path is
 * useChatEngine's (useChatEngine.toolLimit.test.tsx in chat-core).
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function pausedTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Reconcile every account",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    toolLimitPrompt: {
      requestId: "req-1",
      callsMade: 4,
      softLimit: 4,
      hardLimit: 10,
    },
    ...overrides,
  };
}

function renderBubble(turn: Turn, onToolLimitAnswer = vi.fn()) {
  const view = render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onToolLimitAnswer={onToolLimitAnswer}
    />
  );
  return { ...view, onToolLimitAnswer };
}

const QUESTION = "The assistant has made 4 tool calls for this answer. Continue?";

describe("MessageBubble — the tool-limit prompt", () => {
  it("asks the same question when the answer has no hard limit", () => {
    renderBubble(
      pausedTurn({
        toolLimitPrompt: {
          requestId: "req-1",
          callsMade: 4,
          softLimit: 4,
          hardLimit: null,
        },
      })
    );
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
    expect(screen.queryByText(/null|NaN|undefined| of /)).not.toBeInTheDocument();
  });

  it("asks inline, with Continue and Stop here", () => {
    renderBubble(pausedTurn());
    expect(screen.getByRole("group", { name: /continue with more tool calls/i })).toBeVisible();
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop here" })).toBeInTheDocument();
    // Inline, never a modal with typed input.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("Continue answers true", async () => {
    const { onToolLimitAnswer } = renderBubble(pausedTurn());
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onToolLimitAnswer).toHaveBeenCalledWith("turn-1", true);
  });

  it("Stop here answers false", async () => {
    const { onToolLimitAnswer } = renderBubble(pausedTurn());
    await userEvent.click(screen.getByRole("button", { name: "Stop here" }));
    expect(onToolLimitAnswer).toHaveBeenCalledWith("turn-1", false);
  });

  it("is keyboard accessible: no button grabs focus, the card is focusable, Tab reaches the buttons", async () => {
    const { onToolLimitAnswer } = renderBubble(pausedTurn());
    const card = screen.getByTestId("tool-limit-prompt");
    expect(card).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("button", { name: "Continue" })).not.toHaveFocus();
    card.focus();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Continue" })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Stop here" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(onToolLimitAnswer).toHaveBeenCalledWith("turn-1", false);
  });

  it("never steals focus from the composer (WCAG 3.2.2) — a keystroke there answers nothing", async () => {
    const onToolLimitAnswer = vi.fn();
    render(
      <>
        <textarea aria-label="Message" />
        <MessageBubble
          turn={pausedTurn({ toolLimitPrompt: undefined })}
          detailedView={false}
          appDisplayName="Acme Assistant"
          popupCount={0}
          onInlineConnect={vi.fn()}
          onToolLimitAnswer={onToolLimitAnswer}
        />
      </>
    );
    const composer = screen.getByRole("textbox", { name: "Message" });
    composer.focus();
    expect(composer).toHaveFocus();

    // The prompt arrives while the employee is typing.
    const { rerender } = render(<></>);
    rerender(
      <MessageBubble
        turn={pausedTurn()}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
        onToolLimitAnswer={onToolLimitAnswer}
      />
    );
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    expect(composer).toHaveFocus();
    await userEvent.keyboard(" {Enter}");
    expect(onToolLimitAnswer).not.toHaveBeenCalled();
  });

  it("disappears once answered, timed out or the turn ended", () => {
    const { rerender } = renderBubble(pausedTurn());
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    // useChatEngine drops `toolLimitPrompt` on a reply or a timeout …
    rerender(
      <MessageBubble
        turn={pausedTurn({ toolLimitPrompt: undefined })}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
        onToolLimitAnswer={vi.fn()}
      />
    );
    expect(screen.queryByText(QUESTION)).not.toBeInTheDocument();
    // … and a turn that is no longer pending never shows one.
    rerender(
      <MessageBubble
        turn={pausedTurn({ status: "done", responseText: "Done." })}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
        onToolLimitAnswer={vi.fn()}
      />
    );
    expect(screen.queryByTestId("tool-limit-prompt")).not.toBeInTheDocument();
  });
});

describe("MessageBubble — a turn paused for the desktop", () => {
  it("says it needs the desktop, with no question and no 'working' line", () => {
    renderBubble(pausedTurn({ toolLimitPrompt: undefined, pausedFor: "desktop" }));
    expect(screen.getByTestId("needs-desktop")).toHaveTextContent(
      "Needs your desktop — open the CollHive desktop app to continue"
    );
    expect(screen.queryByTestId("tool-limit-prompt")).not.toBeInTheDocument();
    expect(screen.queryByText(/is working/)).not.toBeInTheDocument();
  });

  it("shows nothing about the desktop once the turn goes on", () => {
    renderBubble(pausedTurn({ toolLimitPrompt: undefined, pausedFor: undefined }));
    expect(screen.queryByTestId("needs-desktop")).not.toBeInTheDocument();
  });

  it("a soft-limit pause shows the stored question and no 'working' line", () => {
    renderBubble(pausedTurn({ pausedFor: "tool_limit" }));
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    expect(screen.queryByText(/is working/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("needs-desktop")).not.toBeInTheDocument();
  });
});
