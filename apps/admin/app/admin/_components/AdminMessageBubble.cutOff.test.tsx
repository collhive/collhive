/**
 * The Admin Assistant shows the same note under an answer that
 * ended on the model's output limit, and offers no Continue and no Retry (the
 * panel has neither). The real AdminMessageBubble over chat-ui's MessageBubble.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { AdminTurn } from "../_lib/adminTurn";
import { AdminMessageBubble } from "./AdminMessageBubble";

function turn(overrides: Partial<AdminTurn> = {}): AdminTurn {
  return {
    id: "t1",
    userText: "list the blocks",
    responseText: "There are three blocks and",
    status: "done",
    traceEvents: [],
    ...overrides,
  };
}

describe("AdminMessageBubble — a cut-off answer", () => {
  it("keeps the text and shows the note, with no Continue or Retry", () => {
    render(<AdminMessageBubble turn={turn({ cutOff: true })} detailedView={false} />);
    expect(screen.getByText("There are three blocks and")).toBeTruthy();
    expect(screen.getByTestId("cut-off-note").textContent).toBe(
      "This answer was cut off — the model reached its length limit."
    );
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("words a context-window stop for the long conversation", () => {
    render(
      <AdminMessageBubble
        turn={turn({ cutOff: true, cutOffReason: "context_window" })}
        detailedView={false}
      />
    );
    expect(screen.getByTestId("cut-off-note").textContent).toContain(
      "the conversation is too long for the model to finish it"
    );
  });

  it("shows no note on a whole answer", () => {
    render(<AdminMessageBubble turn={turn()} detailedView={false} />);
    expect(screen.queryByTestId("cut-off-note")).toBeNull();
  });
});
