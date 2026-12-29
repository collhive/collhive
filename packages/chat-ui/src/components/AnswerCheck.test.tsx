/**
 * The Answer check under an answer: the button (only while a check is available), the spinner
 * while it runs (and the re-read of a check that was running at load), the verdict icons, the
 * issue panel (most severe first as the server sends them, quote highlight, Esc and focus),
 * and the inline error that offers the button again.
 */

import { ApiError } from "@collhive/api-client";
import type { AnswerCheckOut } from "@collhive/types";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import AnswerCheck from "./AnswerCheck";

const ISSUES: AnswerCheckOut["issues"] = [
  {
    severity: "critical",
    quote: "Sydney",
    problem: "The capital is Canberra.",
    quote_matched: true,
  },
  { severity: "minor", quote: "not there", problem: "A slip.", quote_matched: false },
];
const DONE: AnswerCheckOut = { state: "done", verdict: "likely_wrong", issues: ISSUES };

function setup(over: Partial<React.ComponentProps<typeof AnswerCheck>> = {}) {
  const onCheck = vi.fn().mockResolvedValue(DONE);
  const onRead = vi.fn().mockResolvedValue(null);
  const root = document.createElement("div");
  root.textContent = "The capital of Australia is Sydney.";
  document.body.appendChild(root);
  const utils = render(
    <AnswerCheck
      messageId="m1"
      initial={{ state: "available", issues: [] }}
      onCheck={onCheck}
      onRead={onRead}
      getAnswerRoot={() => root}
      {...over}
    />
  );
  return { onCheck, onRead, root, ...utils };
}

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = "";
});

describe("AnswerCheck", () => {
  it("offers the button only while a check is available", () => {
    setup();
    expect(screen.getByRole("button", { name: "Check this answer" })).toBeTruthy();
  });

  it("draws nothing for an answer that offers no check", () => {
    const { container } = setup({ initial: null });
    expect(container.querySelector('[data-testid="answer-check"]')).toBeNull();
  });

  it("runs the check, shows a spinner meanwhile, then the verdict icon and opens the issues", async () => {
    let finish!: (v: AnswerCheckOut) => void;
    const onCheck = vi.fn().mockReturnValue(new Promise<AnswerCheckOut>((r) => (finish = r)));
    setup({ onCheck });
    await userEvent.click(screen.getByRole("button", { name: "Check this answer" }));
    expect(screen.getByRole("status", { name: "Checking this answer" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Check this answer" })).toBeNull();
    await act(async () => finish(DONE));
    expect(await screen.findByRole("button", { name: "Answer check: Likely wrong" })).toBeTruthy();
    const issues = screen.getAllByTestId("answer-check-issue");
    expect(issues[0].textContent).toContain("critical");
    expect(issues[0].textContent).toContain("The capital is Canberra.");
    expect(issues[1].textContent).toContain("minor");
  });

  it("names each verdict on its icon and says so when nothing was found", async () => {
    setup({ initial: { state: "done", verdict: "holds_up", issues: [] } });
    const icon = screen.getByRole("button", { name: "Answer check: Holds up" });
    await userEvent.click(icon);
    expect(screen.getByText("No significant problem was found.")).toBeTruthy();
  });

  it("labels the doubts verdict", () => {
    setup({ initial: { state: "done", verdict: "doubts", issues: [] } });
    expect(screen.getByRole("button", { name: "Answer check: Doubts" })).toBeTruthy();
  });

  it("selects a matched quote in the answer on click and leaves an unmatched one inert", async () => {
    const { root } = setup({ initial: DONE });
    await userEvent.click(screen.getByRole("button", { name: "Answer check: Likely wrong" }));
    const quote = screen.getByRole("button", { name: /Sydney/ });
    await userEvent.click(quote);
    expect(window.getSelection()?.toString()).toBe("Sydney");
    expect(root.textContent).toBe("The capital of Australia is Sydney.");
    // The unmatched quote is shown but is not a button.
    expect(screen.getByText("“not there”").closest("button")).toBeNull();
  });

  it("closes the panel with Escape and returns focus to the icon", async () => {
    setup({ initial: DONE });
    const icon = screen.getByRole("button", { name: "Answer check: Likely wrong" });
    await userEvent.click(icon);
    expect(screen.getByTestId("answer-check-panel")).toBeTruthy();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByTestId("answer-check-panel")).toBeNull();
    expect(document.activeElement).toBe(icon);
  });

  it("names its own reason when the server refused the check", async () => {
    const cases: [string, string][] = [
      ["check_too_long", "This answer is too long for the check model."],
      ["check_no_model", "This persona has no model set up to check answers."],
    ];
    for (const [code, text] of cases) {
      const onCheck = vi.fn().mockRejectedValue(new ApiError(409, { code, message: "x" } as never));
      const onRead = vi.fn().mockResolvedValue({ state: "available", issues: [] });
      const { unmount } = setup({ onCheck, onRead });
      await userEvent.click(screen.getByRole("button", { name: "Check this answer" }));
      const alert = await screen.findByRole("alert");
      expect(alert.textContent).toBe(text);
      expect(alert.textContent).not.toContain("Try again");
      unmount();
    }
  });

  it("shows a short error and offers the button again when the check could not be done", async () => {
    const onCheck = vi.fn().mockRejectedValue(new Error("502"));
    const onRead = vi.fn().mockResolvedValue({ state: "available", issues: [] });
    setup({ onCheck, onRead });
    await userEvent.click(screen.getByRole("button", { name: "Check this answer" }));
    expect((await screen.findByRole("alert")).textContent).toContain("could not be checked");
    expect(screen.getByRole("button", { name: "Check this answer" })).toBeTruthy();
  });

  it("takes the stored result when another click already finished the check", async () => {
    const onCheck = vi.fn().mockRejectedValue(new Error("409"));
    const onRead = vi.fn().mockResolvedValue(DONE);
    setup({ onCheck, onRead });
    await userEvent.click(screen.getByRole("button", { name: "Check this answer" }));
    expect(await screen.findByRole("button", { name: "Answer check: Likely wrong" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("reads again until a check that was running at load settles", async () => {
    vi.useFakeTimers();
    const onRead = vi
      .fn()
      .mockResolvedValueOnce({ state: "running", issues: [] })
      .mockResolvedValueOnce(DONE);
    setup({ initial: { state: "running", issues: [] }, onRead });
    expect(screen.getByRole("status", { name: "Checking this answer" })).toBeTruthy();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(screen.getByRole("status", { name: "Checking this answer" })).toBeTruthy();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(screen.getByRole("button", { name: "Answer check: Likely wrong" })).toBeTruthy();
    expect(onRead).toHaveBeenCalledTimes(2);
  });

  it("reads the state once for an answer streamed in this session", async () => {
    const onRead = vi.fn().mockResolvedValue({ state: "available", issues: [] });
    setup({ initial: undefined, onRead });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Check this answer" })).toBeTruthy()
    );
    expect(onRead).toHaveBeenCalledTimes(1);
  });

  it("shows the usage line under the issues", async () => {
    setup({
      initial: {
        ...DONE,
        usage: {
          input_tokens: 100,
          output_tokens: 50,
          total_tokens: 150,
          tokens_partial: false,
          models: [],
        },
      },
    });
    await userEvent.click(screen.getByRole("button", { name: "Answer check: Likely wrong" }));
    expect(screen.getByTestId("usage-line")).toBeTruthy();
  });

  it("reads the state again when the answer's text changes (a Continue)", async () => {
    const onRead = vi.fn().mockResolvedValue({ state: "available", issues: [] });
    const props = {
      messageId: "m1",
      initial: undefined,
      onCheck: vi.fn(),
      onRead,
      getAnswerRoot: () => null,
    };
    const { rerender } = render(<AnswerCheck {...props} version={10} />);
    await waitFor(() => expect(onRead).toHaveBeenCalledTimes(1));
    rerender(<AnswerCheck {...props} version={25} />);
    await waitFor(() => expect(onRead).toHaveBeenCalledTimes(2));
  });
});
