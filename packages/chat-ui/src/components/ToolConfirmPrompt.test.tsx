/**
 * The "ask before running" card, inline in the real MessageBubble
 * (and ToolConfirmPrompt) against hand-built `Turn` fixtures. The frame →
 * `Turn.toolConfirmPrompt` → reply path is useChatEngine's
 * (useChatEngine.toolConfirm.test.tsx in chat-core). Web and the desktop app render
 * this same component.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";
import TracePanel from "./TracePanel";

function confirmTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Ship 40 units to the depot",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    pausedFor: "tool_confirm",
    toolConfirmPrompt: {
      requestId: "req-1",
      tool: "transfer",
      server: "Inventory",
      arguments: [
        { name: "to", value: "savings", truncated: false },
        { name: "memo", value: "<b>long</b> text", truncated: true },
        { name: "link", value: "[x](https://evil.example)", truncated: false },
      ],
      moreArguments: 2,
      dontAskAgainOffered: false,
      destructive: false,
    },
    ...overrides,
  };
}

function renderBubble(turn: Turn, onToolConfirm = vi.fn()) {
  const view = render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onToolConfirm={onToolConfirm}
    />
  );
  return { ...view, onToolConfirm };
}

describe("MessageBubble — the tool card", () => {
  it("is a group labelled by its heading, with the tool, server and fixed copy", () => {
    renderBubble(confirmTurn());
    const group = screen.getByRole("group", { name: "Approve this action?" });
    expect(within(group).getByText("transfer").tagName).toBe("STRONG");
    expect(group).toHaveTextContent("transfer on Inventory");
    expect(group).toHaveTextContent("Nothing has run yet. The assistant wants to run this tool.");
    expect(group).toHaveTextContent("No answer within 24 hours counts as Decline.");
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Decline" })).toBeEnabled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("lists the arguments as plain text and marks shortened values", () => {
    const { container } = renderBubble(confirmTurn());
    const card = screen.getByTestId("tool-confirm-prompt");
    expect(within(card).getByText("to")).toBeInTheDocument();
    expect(within(card).getByText("savings")).toBeInTheDocument();
    expect(within(card).getByText("<b>long</b> text…")).toBeInTheDocument();
    expect(within(card).getByText("[x](https://evil.example)")).toBeInTheDocument();
    expect(container.querySelector("a")).toBeNull();
    expect(card.querySelector("b")).toBeNull();
  });

  it("says how many arguments are not shown, only when some are left out", () => {
    const { unmount } = renderBubble(confirmTurn());
    expect(screen.getByText("2 more arguments not shown")).toBeInTheDocument();
    unmount();
    const prompt = confirmTurn().toolConfirmPrompt;
    renderBubble(confirmTurn({ toolConfirmPrompt: prompt && { ...prompt, moreArguments: 1 } }));
    expect(screen.getByText("1 more argument not shown")).toBeInTheDocument();
    renderBubble(confirmTurn({ toolConfirmPrompt: prompt && { ...prompt, moreArguments: 0 } }));
    expect(screen.getAllByText(/more arguments? not shown/)).toHaveLength(1);
  });

  it("Approve calls back with true; both buttons then lock and Approve says Sending…", async () => {
    const { onToolConfirm } = renderBubble(confirmTurn());
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onToolConfirm).toHaveBeenCalledExactlyOnceWith("turn-1", true, undefined);
    expect(screen.getByRole("button", { name: "Sending…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Decline" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Decline" }));
    expect(onToolConfirm).toHaveBeenCalledTimes(1);
  });

  it("Decline calls back with false; Decline says Sending…", async () => {
    const { onToolConfirm } = renderBubble(confirmTurn());
    await userEvent.click(screen.getByRole("button", { name: "Decline" }));
    expect(onToolConfirm).toHaveBeenCalledExactlyOnceWith("turn-1", false, undefined);
    expect(screen.getByRole("button", { name: "Sending…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  describe("Approve and don't ask again", () => {
    const offered = (destructive: boolean) => {
      const prompt = confirmTurn().toolConfirmPrompt;
      return confirmTurn({
        toolConfirmPrompt: prompt && { ...prompt, dontAskAgainOffered: true, destructive },
      });
    };

    it("is not shown unless the server offers it: exactly two buttons", () => {
      renderBubble(confirmTurn());
      expect(
        within(screen.getByTestId("tool-confirm-prompt"))
          .getAllByRole("button")
          .map((b) => b.textContent)
      ).toEqual(["Approve", "Decline"]);
      expect(screen.queryByText(/won't ask|don't ask again/i)).toBeNull();
    });

    it("shows three buttons when offered, with the broader approval leading on a non-destructive tool", () => {
      renderBubble(offered(false));
      expect(
        within(screen.getByTestId("tool-confirm-prompt"))
          .getAllByRole("button")
          .map((b) => b.textContent)
      ).toEqual(["Approve and don't ask again", "Approve", "Decline"]);
      const card = screen.getByTestId("tool-confirm-prompt");
      expect(card).toHaveTextContent("Settings → Tools I'm not asked about");
      const lead = screen.getByRole("button", { name: "Approve and don't ask again" });
      const plain = screen.getByRole("button", { name: "Approve" });
      // primary = solid accent fill; ghost = transparent
      expect(lead.style.background).not.toBe(plain.style.background);
      expect(plain.style.background).toBe(
        screen.getByRole("button", { name: "Decline" }).style.background
      );
    });

    it("on a destructive tool plain Approve leads and don't-ask-again is secondary", () => {
      renderBubble(offered(true));
      expect(
        within(screen.getByTestId("tool-confirm-prompt"))
          .getAllByRole("button")
          .map((b) => b.textContent)
      ).toEqual(["Approve", "Approve and don't ask again", "Decline"]);
      const lead = screen.getByRole("button", { name: "Approve" });
      const other = screen.getByRole("button", { name: "Approve and don't ask again" });
      expect(lead.style.background).not.toBe(other.style.background);
      expect(other.style.background).toBe(
        screen.getByRole("button", { name: "Decline" }).style.background
      );
    });

    it("ties the hint to the don't-ask-again button", () => {
      renderBubble(offered(false));
      const button = screen.getByRole("button", { name: "Approve and don't ask again" });
      expect(button).toHaveAccessibleDescription(/You can undo this in Settings/);
    });

    it("each button sends its own reply", async () => {
      const a = renderBubble(offered(false));
      await userEvent.click(screen.getByRole("button", { name: "Approve and don't ask again" }));
      expect(a.onToolConfirm).toHaveBeenCalledExactlyOnceWith("turn-1", true, true);
      expect(
        within(screen.getByTestId("tool-confirm-prompt"))
          .getAllByRole("button")
          .every((b) => (b as HTMLButtonElement).disabled)
      ).toBe(true);
      a.unmount();
      const b = renderBubble(offered(false));
      await userEvent.click(screen.getByRole("button", { name: "Approve" }));
      expect(b.onToolConfirm.mock.calls[0].slice(0, 2)).toEqual(["turn-1", true]);
      expect(b.onToolConfirm.mock.calls[0][2]).toBeFalsy();
      b.unmount();
      const c = renderBubble(offered(false));
      await userEvent.click(screen.getByRole("button", { name: "Decline" }));
      expect(c.onToolConfirm.mock.calls[0].slice(0, 2)).toEqual(["turn-1", false]);
      expect(c.onToolConfirm.mock.calls[0][2]).toBeFalsy();
    });
  });

  it("announces the card politely", () => {
    renderBubble(confirmTurn());
    expect(screen.getByRole("status")).toHaveTextContent(
      "The assistant is asking you to approve an action."
    );
  });

  it("does not render without a handler, for a finished turn, or without a card", () => {
    const { unmount } = render(
      <MessageBubble
        turn={confirmTurn()}
        detailedView={false}
        appDisplayName="A"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
    unmount();
    renderBubble(confirmTurn({ status: "done" }));
    expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
  });
});

describe("TracePanel — the tool_confirm row", () => {
  const event = (outcome: string, sequence: number) => ({
    type: "trace_event" as const,
    event_type: "tool_confirm",
    sequence,
    actor: "supervisor",
    payload: { call_id: "c", prompt_id: "", server: "Inventory", tool: "transfer", outcome },
  });

  it("words each outcome, with no raw event name", () => {
    render(
      <TracePanel
        events={[
          event("approved", 1),
          event("declined", 2),
          event("expired", 3),
          event("not_preapproved", 4),
          event("stopped", 5),
          event("approved_dont_ask_again", 6),
        ]}
        done={false}
      />
    );
    expect(screen.getByText("Tool approved: transfer")).toBeInTheDocument();
    expect(screen.getByText("Tool declined: transfer")).toBeInTheDocument();
    expect(screen.getByText("Tool request expired: transfer")).toBeInTheDocument();
    expect(screen.getByText("Tool request stopped: transfer")).toBeInTheDocument();
    expect(
      screen.getByText("Tool not approved for this automation step: transfer")
    ).toBeInTheDocument();
    expect(screen.getByText("Tool approved, won't ask again: transfer")).toBeInTheDocument();
    expect(screen.queryByText("tool_confirm")).not.toBeInTheDocument();
  });
});
