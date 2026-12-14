/**
 * The conversation's "Usage" panel: total tokens and estimated
 * cost, with a breakdown by model. It renders what the server sent: a field
 * whose Tokens or Cost box is off is absent.
 */
import type { ConversationUsageOut } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import ConversationUsagePanel from "./ConversationUsagePanel";

const FULL: ConversationUsageOut = {
  input_tokens: 30_000,
  output_tokens: 8_000,
  total_tokens: 38_000,
  tokens_partial: false,
  cost_usd: "0.21000000",
  cost_partial: false,
  models: [
    {
      model_id: "m1",
      model: "Big",
      calls: 12,
      input_tokens: 25_000,
      output_tokens: 7_000,
      cost_usd: "0.19000000",
      cost_partial: false,
    },
    {
      model_id: "m2",
      model: "Small",
      calls: 9,
      input_tokens: 5_000,
      output_tokens: 1_000,
      cost_usd: "0.02000000",
      cost_partial: false,
    },
  ],
};

function open(load: () => Promise<ConversationUsageOut>, onClose = vi.fn()) {
  render(<ConversationUsagePanel title="Q3 plan" load={load} onClose={onClose} />);
  return onClose;
}

describe("ConversationUsagePanel", () => {
  it("shows the total and the breakdown by model", async () => {
    open(() => Promise.resolve(FULL));
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId("usage-total").textContent).toBe("38k tokens · ≈ $0.210")
    );
    const rows = screen.getAllByTestId("usage-model-row");
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("Big");
    expect(rows[0].textContent).toContain("12 calls");
    expect(rows[0].textContent).toContain("32k tokens");
    expect(rows[0].textContent).toContain("≈ $0.190");
    expect(rows[1].textContent).toContain("Small");
  });

  it("says partial when something is left out of the cost", async () => {
    open(() => Promise.resolve({ ...FULL, cost_partial: true }));
    await waitFor(() =>
      expect(screen.getByTestId("usage-total").textContent).toBe("38k tokens · ≈ $0.210 (partial)")
    );
  });

  it("names answers from before the model was recorded", async () => {
    open(() =>
      Promise.resolve({
        ...FULL,
        models: [
          {
            model_id: null,
            model: null,
            calls: 3,
            input_tokens: 100,
            output_tokens: 50,
            cost_usd: null,
            cost_partial: true,
          },
        ],
      })
    );
    await waitFor(() => expect(screen.getByTestId("usage-model-row")).toBeInTheDocument());
    expect(screen.getByTestId("usage-model-row").textContent).toContain(
      "Earlier answers (model not recorded)"
    );
    expect(screen.getByTestId("usage-model-row").textContent).not.toContain("$");
  });

  it("shows tokens only when the server sent no cost", async () => {
    const tokensOnly: ConversationUsageOut = {
      input_tokens: 10,
      output_tokens: 5,
      total_tokens: 15,
      tokens_partial: false,
      models: [{ model_id: "m1", model: "Big", calls: 1, input_tokens: 10, output_tokens: 5 }],
    };
    open(() => Promise.resolve(tokensOnly));
    await waitFor(() => expect(screen.getByTestId("usage-total").textContent).toBe("15 tokens"));
    expect(screen.getByRole("dialog").textContent).not.toContain("$");
  });

  it("shows the cost alone when the server sent no token counts", async () => {
    const costOnly: ConversationUsageOut = {
      tokens_partial: false,
      cost_usd: "0.21000000",
      cost_partial: false,
      models: [
        { model_id: "m1", model: "Big", calls: 2, cost_usd: "0.21000000", cost_partial: false },
      ],
    };
    open(() => Promise.resolve(costOnly));
    await waitFor(() => expect(screen.getByTestId("usage-total").textContent).toBe("≈ $0.210"));
    expect(screen.getByTestId("usage-model-row").textContent).toBe("Big · 2 calls · ≈ $0.210");
    expect(screen.getByRole("dialog").textContent).not.toContain("tokens");
  });

  it("says so when there is nothing yet", async () => {
    open(() =>
      Promise.resolve({
        input_tokens: 0,
        output_tokens: 0,
        total_tokens: 0,
        tokens_partial: false,
        cost_usd: "0",
        cost_partial: false,
        models: [],
      })
    );
    await waitFor(() => expect(screen.getByText("No usage yet.")).toBeInTheDocument());
  });

  it("shows an error when it cannot load", async () => {
    open(() => Promise.reject(new Error("boom")));
    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toContain("Couldn't load usage")
    );
  });

  it("closes", async () => {
    const onClose = open(() => Promise.resolve(FULL));
    await waitFor(() => expect(screen.getByTestId("usage-total")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /close/i }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("ConversationUsagePanel - keys", () => {
  it("renders several models without a model id with no duplicate-key warning", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    open(() =>
      Promise.resolve({
        input_tokens: 3,
        output_tokens: 3,
        total_tokens: 6,
        tokens_partial: false,
        models: [
          { model_id: null, model: null, calls: 1, input_tokens: 1, output_tokens: 1 },
          { model_id: null, model: "Renamed", calls: 1, input_tokens: 2, output_tokens: 2 },
        ],
      })
    );
    await waitFor(() => expect(screen.getAllByTestId("usage-model-row")).toHaveLength(2));
    expect(spy.mock.calls.flat().join(" ")).not.toMatch(/same key|unique "key"/);
    spy.mockRestore();
  });
});
