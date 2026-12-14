/**
 * The `ask_user` tool's question card, inline in the real
 * MessageBubble (and UserChoicePrompt / UserChoiceSummary) against hand-built
 * `Turn` fixtures. The frame → `Turn.userChoicePrompt` → reply path is
 * useChatEngine's (useChatEngine.userChoice.test.tsx in chat-core). Web and the
 * desktop app render this same component.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const QUESTION = "Which contract should I update?";

function askingTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Update the contract",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    pausedFor: "user_choice",
    userChoicePrompt: {
      requestId: "req-1",
      question: QUESTION,
      options: [
        { label: "Contract A", description: "Signed in March" },
        { label: "Contract B", description: null },
        { label: "<b>Contract C</b>", description: "[link](https://evil.example)" },
      ],
      multiple: false,
      allowOther: true,
    },
    ...overrides,
  };
}

function renderBubble(turn: Turn, onUserChoiceAnswer = vi.fn()) {
  const view = render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onUserChoiceAnswer={onUserChoiceAnswer}
    />
  );
  return { ...view, onUserChoiceAnswer };
}

describe("MessageBubble — the ask_user card", () => {
  it("is a real fieldset whose legend is the question, with a radio group and each description", () => {
    renderBubble(askingTurn());
    const group = screen.getByRole("group", { name: QUESTION });
    expect(group.tagName).toBe("FIELDSET");
    expect(within(group).getAllByRole("radio")).toHaveLength(4); // 3 options + Other
    expect(within(group).queryAllByRole("checkbox")).toHaveLength(0);
    expect(screen.getByRole("radio", { name: /Contract A/ })).toHaveAccessibleDescription(
      "Signed in March"
    );
    expect(screen.getByRole("textbox", { name: "Other" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Skip" })).toBeEnabled();
    // Inline in the bubble, never a modal.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("renders the model's text as plain text: no markup, no links", () => {
    const { container } = renderBubble(askingTurn());
    const card = screen.getByTestId("user-choice-prompt");
    expect(within(card).getByText("<b>Contract C</b>")).toBeInTheDocument();
    expect(within(card).getByText("[link](https://evil.example)")).toBeInTheDocument();
    expect(container.querySelector("a")).toBeNull();
    expect(card.querySelector("b")).toBeNull();
    // It says the options are the assistant's own words.
    expect(card).toHaveTextContent(/written by the assistant/i);
  });

  it("does not move focus itself (the screen focuses the card container) and announces politely", () => {
    renderBubble(askingTurn());
    expect(screen.getByRole("radio", { name: /Contract A/ })).not.toHaveFocus();
    expect(screen.getByTestId("user-choice-prompt")).toHaveAttribute("tabindex", "-1");
    const live = screen.getByRole("status");
    expect(live).toHaveAttribute("aria-live", "polite");
    expect(live).toHaveTextContent(`The assistant is asking you to choose. ${QUESTION}`);
  });

  it("submits one picked option", async () => {
    const { onUserChoiceAnswer } = renderBubble(askingTurn());
    await userEvent.click(screen.getByRole("radio", { name: /Contract B/ }));
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(onUserChoiceAnswer).toHaveBeenCalledWith("turn-1", {
      answer: ["Contract B"],
      otherText: null,
    });
  });

  it("is keyboard operable: arrows pick, Tab reaches Submit, Enter submits", async () => {
    const { onUserChoiceAnswer } = renderBubble(askingTurn());
    screen.getByRole("radio", { name: /Contract A/ }).focus();
    await userEvent.keyboard("{ArrowDown}"); // from the first radio to the second
    expect(screen.getByRole("radio", { name: /Contract B/ })).toBeChecked();
    await userEvent.tab(); // out of the radio group into the Other text field
    expect(screen.getByRole("textbox", { name: "Other" })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Submit" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(onUserChoiceAnswer).toHaveBeenCalledWith("turn-1", {
      answer: ["Contract B"],
      otherText: null,
    });
  });

  it("typing under Other chooses it instead of the picked option, and submits with Enter", async () => {
    const { onUserChoiceAnswer } = renderBubble(askingTurn());
    await userEvent.click(screen.getByRole("radio", { name: /Contract A/ }));
    await userEvent.type(screen.getByRole("textbox", { name: "Other" }), "  the old one{Enter}");
    expect(onUserChoiceAnswer).toHaveBeenCalledWith("turn-1", {
      answer: [],
      otherText: "the old one",
    });
  });

  it("does not submit the Other row without text", async () => {
    renderBubble(askingTurn());
    const radios = screen.getAllByRole("radio");
    await userEvent.click(radios[radios.length - 1]); // Other
    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  });

  it("offers checkboxes for several answers and submits them in the order offered", async () => {
    const { onUserChoiceAnswer } = renderBubble(
      askingTurn({
        userChoicePrompt: {
          requestId: "req-1",
          question: QUESTION,
          options: [{ label: "A" }, { label: "B" }, { label: "C" }],
          multiple: true,
          allowOther: false,
        },
      })
    );
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument(); // no Other row
    await userEvent.click(screen.getByRole("checkbox", { name: "C" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "A" }));
    await userEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(onUserChoiceAnswer).toHaveBeenCalledWith("turn-1", {
      answer: ["A", "C"],
      otherText: null,
    });
  });

  it("Skip declines", async () => {
    const { onUserChoiceAnswer } = renderBubble(askingTurn());
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(onUserChoiceAnswer).toHaveBeenCalledWith("turn-1", { declined: true });
  });

  it("is gone once the prompt is cleared or the turn has ended", () => {
    renderBubble(askingTurn({ userChoicePrompt: undefined }));
    expect(screen.queryByTestId("user-choice-prompt")).not.toBeInTheDocument();
  });

  it("renders nothing without a handler to answer it", () => {
    render(
      <MessageBubble
        turn={askingTurn()}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    expect(screen.queryByTestId("user-choice-prompt")).not.toBeInTheDocument();
  });
});

describe("MessageBubble — answered questions collapse", () => {
  it("shows 'You chose: …' above the answer, and 'No answer, skipped' for a skip", () => {
    renderBubble(
      askingTurn({
        status: "done",
        pausedFor: undefined,
        userChoicePrompt: undefined,
        responseText: "Updated Contract B.",
        userChoices: [
          {
            question: QUESTION,
            options: [{ label: "Contract A" }, { label: "Contract B" }],
            multiple: false,
            allowOther: true,
            outcome: "answered",
            answer: ["Contract B"],
            otherText: null,
          },
          {
            question: "Notify the owner?",
            options: [{ label: "Yes" }, { label: "No" }],
            multiple: false,
            allowOther: false,
            outcome: "expired",
            answer: [],
            otherText: null,
          },
        ],
      })
    );
    const [first, second] = screen.getAllByTestId("user-choice-summary");
    expect(first).toHaveTextContent(QUESTION);
    expect(first).toHaveTextContent("You chose: Contract B");
    expect(second).toHaveTextContent("No answer, skipped");
    expect(screen.queryByTestId("user-choice-prompt")).not.toBeInTheDocument();
    expect(screen.getByText("Updated Contract B.")).toBeInTheDocument();
  });
});
