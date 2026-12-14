/** The assistant's answer in the real MessageBubble is drawn as Markdown. */
import type { Turn } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Give me **a report**",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    userMessageId: "msg-1",
    messageId: "msg-2",
    ...overrides,
  };
}

function bubble(t: Turn) {
  return (
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

const REPORT =
  "## Q3\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nSee [the file](https://example.com/q3).";

describe("MessageBubble — Markdown answers", () => {
  it("draws the answer as a heading, a table and a guarded link", () => {
    render(bubble(turn({ responseText: REPORT })));
    const answer = screen.getByTestId("assistant-bubble");
    expect(answer.querySelector("h3")?.textContent).toBe("Q3");
    expect(answer.querySelectorAll("th")).toHaveLength(2);
    const a = answer.querySelector("a");
    expect(a?.getAttribute("target")).toBe("_blank");
    expect(a?.getAttribute("rel")).toBe("noopener noreferrer nofollow");
  });

  it("turns a streaming answer into formatted output as chunks arrive", async () => {
    const { rerender } = render(bubble(turn({ status: "pending", responseText: "## Q" })));
    await act(async () => {
      rerender(bubble(turn({ status: "pending", responseText: "## Q3\n\n| a | b |\n|---|--" })));
    });
    await act(async () => {
      rerender(bubble(turn({ status: "pending", responseText: REPORT })));
    });
    await waitFor(() => {
      expect(screen.getByTestId("assistant-bubble").querySelectorAll("th")).toHaveLength(2);
    });
    // The turn finishing shows the final text at once.
    rerender(bubble(turn({ status: "done", responseText: `${REPORT}\n\nDone.` })));
    expect(screen.getByText("Done.")).toBeTruthy();
  });

  it("keeps the employee's own message as typed (no Markdown)", () => {
    const { container } = render(bubble(turn({ responseText: "ok" })));
    const user = container.querySelector(".chat-ububble");
    expect(user?.textContent).toBe("Give me **a report**");
    expect(user?.querySelector("strong")).toBeNull();
  });

  it("keeps an error detail and the cut-off note as plain text", () => {
    render(
      bubble(
        turn({
          status: "error",
          errorDetail: "Failed: **not bold** <b>x</b>",
          responseText: "",
        })
      )
    );
    const bub = screen.getByTestId("assistant-bubble");
    expect(bub.textContent).toContain("Failed: **not bold** <b>x</b>");
    expect(bub.querySelector("strong")).toBeNull();
  });

  it("keeps a clarifying question as plain text", () => {
    render(bubble(turn({ isClarification: true, responseText: "Which **one**?" })));
    const bub = screen.getByTestId("assistant-bubble");
    expect(bub.textContent).toContain("Which **one**?");
    expect(bub.querySelector("strong")).toBeNull();
  });

  it("keeps the raw Markdown as the turn's text (the copied text is the source)", () => {
    const t = turn({ responseText: REPORT });
    render(bubble(t));
    // The renderer never rewrites the turn: what is copied or stored is the raw text.
    expect(t.responseText).toBe(REPORT);
    expect(screen.getByTestId("assistant-bubble").textContent).not.toContain("##");
  });
});
