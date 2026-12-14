/**
 * The small usage line under an answer, in the real
 * MessageBubble against hand-built `Turn` fixtures. What the viewer may see is the
 * server's decision (three boxes: Model, Tokens, Cost): the bubble shows exactly what
 * `turn.usage` carries and nothing when it is absent or empty. There is no hover box;
 * the in/out token split is a native `title` on the line, only with token counts.
 */
import type { Turn } from "@collhive/chat-core";
import type { UsageOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const USAGE: UsageOut = {
  input_tokens: 38_000,
  output_tokens: 637,
  total_tokens: 38_637,
  tokens_partial: false,
  cost_usd: "0.00200000",
  cost_partial: false,
  models: ["opus 4", "deepseek 4.1 flash"],
};

// What each box off leaves out of the wire shape: the model names (Model), the token counts
// (Tokens, the three totals and each call's), the cost (Cost, `cost_partial` marks its presence).
function without(usage: UsageOut, ...boxes: ("model" | "tokens" | "cost")[]): UsageOut {
  const out: UsageOut = { ...usage };
  if (boxes.includes("model")) out.models = [];
  if (boxes.includes("tokens")) {
    out.input_tokens = null;
    out.output_tokens = null;
    out.total_tokens = null;
  }
  if (boxes.includes("cost")) {
    out.cost_usd = null;
    out.cost_partial = null;
  }
  return out;
}

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [],
    responseText: "The answer.",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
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
    />
  );
}

describe("MessageBubble - usage line", () => {
  it("shows nothing when the server sent no usage", () => {
    renderBubble(turn());
    expect(screen.queryByTestId("usage-line")).toBeNull();
  });

  it("shows all three: models in call order, tokens, approximate cost", () => {
    renderBubble(turn({ usage: USAGE }));
    expect(screen.getByTestId("usage-line").textContent).toBe(
      "opus 4 + deepseek 4.1 flash · 39k tokens · ≈ $0.002"
    );
  });

  it("puts the in/out split in a native title, with no popover", async () => {
    renderBubble(turn({ usage: USAGE }));
    const line = screen.getByTestId("usage-line");
    expect(line.getAttribute("title")).toBe("38k in / 637 out");
    await userEvent.hover(line);
    await userEvent.click(line);
    expect(screen.queryByTestId("usage-breakdown")).toBeNull();
    expect(screen.queryByRole("button", { name: /Usage/ })).toBeNull();
    expect(screen.queryByText("Persona's run")).toBeNull();
  });

  it.each([
    ["Tokens off", without(USAGE, "tokens"), "opus 4 + deepseek 4.1 flash · ≈ $0.002", false],
    ["Model off", without(USAGE, "model"), "39k tokens · ≈ $0.002", true],
    ["Cost off", without(USAGE, "cost"), "opus 4 + deepseek 4.1 flash · 39k tokens", true],
  ])("%s", (_name, usage, text, hasTitle) => {
    renderBubble(turn({ usage }));
    const line = screen.getByTestId("usage-line");
    expect(line.textContent).toBe(text);
    // The split describes tokens only, so no tokens means no tooltip.
    expect(line.hasAttribute("title")).toBe(hasTitle);
  });

  it("shows the models alone, or the cost alone", () => {
    const { unmount } = renderBubble(turn({ usage: without(USAGE, "tokens", "cost") }));
    expect(screen.getByTestId("usage-line").textContent).toBe("opus 4 + deepseek 4.1 flash");
    unmount();
    renderBubble(turn({ usage: without(USAGE, "model", "tokens") }));
    expect(screen.getByTestId("usage-line").textContent).toBe("≈ $0.002");
  });

  it("renders nothing when no part is left to show", () => {
    renderBubble(turn({ usage: without(USAGE, "model", "tokens", "cost") }));
    expect(screen.queryByTestId("usage-line")).toBeNull();
  });

  it("shows no usage line while the turn is pending or failed", () => {
    renderBubble(turn({ status: "pending", usage: USAGE }));
    expect(screen.queryByTestId("usage-line")).toBeNull();
  });
});
