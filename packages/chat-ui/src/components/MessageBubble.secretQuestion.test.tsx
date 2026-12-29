/**
 * The `ask_user` SECRET question's card, inline in the real MessageBubble (SecretQuestionPrompt /
 * UserChoiceSummary) against hand-built `Turn` fixtures. The reply path
 * (`secret_value` on the `user_choice_reply` frame) is useChatEngine's.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const QUESTION = "I need the password to sign in.";
const SECRET = {
  label: "Password for your example.com account",
  tool: "Browser workspace · browser_type",
  origin: "https://example.com",
};

function askingTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Sign in",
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
      options: [],
      multiple: false,
      allowOther: false,
      secret: SECRET,
    },
    ...overrides,
  };
}

function renderBubble(turn: Turn, onUserChoiceAnswer = vi.fn()) {
  render(
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onUserChoiceAnswer={onUserChoiceAnswer}
    />
  );
  return onUserChoiceAnswer;
}

describe("MessageBubble — the secret question card", () => {
  it("shows the question, the label, the tool and the site, one masked field and the privacy line", () => {
    renderBubble(askingTurn());
    expect(screen.getByRole("group", { name: QUESTION })).toBeInTheDocument();
    expect(screen.getByText(`For: ${SECRET.tool} on ${SECRET.origin}`)).toBeInTheDocument();
    const field = screen.getByLabelText(new RegExp(SECRET.label));
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveAttribute("autocomplete", "off");
    expect(field).toHaveAttribute("maxlength", "1024");
    expect(screen.getByText(/assistant will not see what you type/i)).toBeInTheDocument();
    // No options, no Other row: one field only.
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    expect(screen.getAllByDisplayValue("")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  });

  it("Submit sends the typed value once and clears the field", async () => {
    const user = userEvent.setup();
    const onAnswer = renderBubble(askingTurn());
    const field = screen.getByLabelText(new RegExp(SECRET.label));
    await user.type(field, "hunter2");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(onAnswer).toHaveBeenCalledWith("turn-1", { secretValue: "hunter2" });
    expect(field).toHaveValue("");
  });

  it("Enter submits, and Skip sends no value", async () => {
    const user = userEvent.setup();
    const onAnswer = renderBubble(askingTurn());
    await user.type(screen.getByLabelText(new RegExp(SECRET.label)), "abc{Enter}");
    expect(onAnswer).toHaveBeenLastCalledWith("turn-1", { secretValue: "abc" });
    await user.type(screen.getByLabelText(new RegExp(SECRET.label)), "again");
    await user.click(screen.getByRole("button", { name: "Skip" }));
    expect(onAnswer).toHaveBeenLastCalledWith("turn-1", { declined: true });
  });

  it("renders the model's words as text, never markup", () => {
    renderBubble(
      askingTurn({
        userChoicePrompt: {
          requestId: "req-1",
          question: "<b>bold</b>",
          options: [],
          multiple: false,
          allowOther: false,
          secret: { ...SECRET, label: "[link](https://evil.example)" },
        },
      })
    );
    expect(screen.getByText("<b>bold</b>")).toBeInTheDocument();
    expect(screen.getByText(/\[link\]\(https:\/\/evil\.example\)/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("collapses to 'You gave: <label>' once answered and shows no value, and 'No answer, skipped' on Skip", () => {
    renderBubble(
      askingTurn({
        status: "done",
        userChoicePrompt: undefined,
        pausedFor: undefined,
        userChoices: [
          {
            question: QUESTION,
            options: [],
            multiple: false,
            allowOther: false,
            outcome: "answered",
            answer: [],
            otherText: null,
            secret: SECRET,
          },
          {
            question: "Again?",
            options: [],
            multiple: false,
            allowOther: false,
            outcome: "skipped",
            answer: [],
            otherText: null,
            secret: SECRET,
          },
        ],
      })
    );
    expect(screen.getByText(`You gave: ${SECRET.label}`)).toBeInTheDocument();
    expect(screen.getByText("No answer, skipped")).toBeInTheDocument();
    expect(screen.queryByDisplayValue(/./)).toBeNull();
  });
});
