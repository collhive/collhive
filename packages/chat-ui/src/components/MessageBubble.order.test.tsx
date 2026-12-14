/**
 * Decision 2026-12-06 - the order inside the assistant bubble:
 * answer text, then the reply file list, then the question cards (answered summaries
 * included), then the trailing small print (usage line, error line, retry controls,
 * "Still working on this"). Real MessageBubble; DOM order is the assertion.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const ANSWER = "Here is the answer text.";
const file = { id: "f1", filename: "plan.svg", media_type: "image/svg+xml", byte_size: 1024 };
const usage = {
  input_tokens: 10,
  output_tokens: 5,
  total_tokens: 15,
  tokens_partial: false,
  cost_usd: "0.001",
  cost_partial: false,
  models: ["m"],
};

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [],
    responseText: ANSWER,
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    files: [file],
    ...over,
  };
}

function renderBubble(t: Turn) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onToolConfirm={vi.fn()}
      onToolLimitAnswer={vi.fn()}
      onUserChoiceAnswer={vi.fn()}
      onRetry={vi.fn()}
    />
  );
}

/** True when `a` comes before `b` in document order. */
function before(a: Element, b: Element): boolean {
  return Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
}

const fileList = () => screen.getByRole("button", { name: /Download plan.svg/ });
const answer = () => screen.getByText(ANSWER);

const confirm: Turn["toolConfirmPrompt"] = {
  requestId: "r1",
  tool: "transfer",
  server: "Inventory",
  arguments: [],
  moreArguments: 0,
  dontAskAgainOffered: false,
  destructive: false,
};

describe("assistant bubble order", () => {
  it("puts the reply files under the answer text", () => {
    renderBubble(turn({ status: "done" }));
    expect(before(answer(), fileList())).toBe(true);
  });

  const cards: [string, Partial<Turn>, string][] = [
    [
      "tool approval",
      { pausedFor: "tool_confirm", toolConfirmPrompt: confirm },
      "tool-confirm-prompt",
    ],
    [
      "ask_user",
      {
        pausedFor: "user_choice",
        userChoicePrompt: {
          requestId: "r2",
          question: "Which one?",
          options: [{ label: "A" }, { label: "B" }],
          multiple: false,
          allowOther: false,
        },
      },
      "user-choice-prompt",
    ],
    [
      "tool-call limit",
      {
        pausedFor: "tool_limit",
        toolLimitPrompt: { requestId: "r3", callsMade: 4, softLimit: 4, hardLimit: 10 },
      },
      "tool-limit-prompt",
    ],
  ];

  it.each(cards)("puts the %s card after the answer text and the files", (_n, over, testId) => {
    renderBubble(turn(over));
    const card = screen.getByTestId(testId);
    expect(before(answer(), card)).toBe(true);
    expect(before(fileList(), card)).toBe(true);
  });

  it("puts an answered question's summary under the answer, before the trailing small print", () => {
    renderBubble(
      turn({
        status: "done",
        usage,
        userChoices: [
          {
            question: "Which contract?",
            options: [{ label: "A" }],
            multiple: false,
            allowOther: false,
            outcome: "answered",
            answer: ["A"],
            otherText: null,
          },
        ],
      })
    );
    const summary = screen.getByText(/Which contract\?/);
    expect(before(answer(), summary)).toBe(true);
    expect(before(fileList(), summary)).toBe(true);
    expect(before(summary, screen.getByText(/tokens/i))).toBe(true);
  });

  it("keeps the trailing small print after the cards", () => {
    renderBubble(
      turn({
        stillRunning: true,
        pausedFor: "tool_confirm",
        toolConfirmPrompt: confirm,
      })
    );
    expect(
      before(screen.getByTestId("tool-confirm-prompt"), screen.getByText(/Still working on this/))
    ).toBe(true);
  });

  it("keeps the error line and the retry control after an answered question's summary", () => {
    renderBubble(
      turn({
        status: "error",
        errorDetail: "It broke",
        userChoices: [
          {
            question: "Which contract?",
            options: [{ label: "A" }],
            multiple: false,
            allowOther: false,
            outcome: "answered",
            answer: ["A"],
            otherText: null,
          },
        ],
      })
    );
    const summary = screen.getByText(/Which contract\?/);
    expect(before(fileList(), summary)).toBe(true);
    expect(before(summary, screen.getByText("It broke"))).toBe(true);
    expect(before(summary, screen.getByRole("button", { name: /Retry/ }))).toBe(true);
  });

  it("puts a card after the answer even when no text has streamed (no answer, card first in the bubble)", () => {
    renderBubble(
      turn({
        responseText: "",
        files: undefined,
        pausedFor: "tool_confirm",
        toolConfirmPrompt: confirm,
      })
    );
    expect(screen.getByTestId("tool-confirm-prompt")).toBeInTheDocument();
  });
});
