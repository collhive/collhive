/**
 * The thread's "Earlier messages were summarised to keep this
 * conversation going" line, styled like the title-generated note, with a
 * "Show summary" toggle that reads and shows the summary text.
 */
import { SUMMARY_NOTE_TEXT } from "@collhive/chat-core";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import SummaryNote from "./SummaryNote";

describe("SummaryNote", () => {
  it("shows the quiet line and a collapsed Show summary toggle, reading nothing yet", () => {
    const load = vi.fn().mockResolvedValue("x");
    render(<SummaryNote load={load} />);
    expect(screen.getByTestId("summary-note")).toHaveTextContent(SUMMARY_NOTE_TEXT);
    const toggle = screen.getByRole("button", { name: "Show summary" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("summary-text")).not.toBeInTheDocument();
    expect(load).not.toHaveBeenCalled();
  });

  it("reveals the summary text on Show summary and hides it again", async () => {
    const user = userEvent.setup();
    const load = vi.fn().mockResolvedValue("They are planning a launch.\nBudget: 10k.");
    render(<SummaryNote load={load} />);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    expect(screen.getByRole("button", { name: "Hide summary" })).toHaveAttribute(
      "aria-expanded",
      "true"
    );
    await waitFor(() =>
      expect(screen.getByTestId("summary-text")).toHaveTextContent("They are planning a launch.")
    );
    await user.click(screen.getByRole("button", { name: "Hide summary" }));
    expect(screen.queryByTestId("summary-text")).not.toBeInTheDocument();
  });

  it("says so when the summary could not be read", async () => {
    const user = userEvent.setup();
    render(<SummaryNote load={vi.fn().mockRejectedValue(new Error("404"))} />);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    await waitFor(() =>
      expect(screen.getByTestId("summary-text")).toHaveTextContent(
        "The summary could not be loaded."
      )
    );
  });

  it("says there is no summary of the latest run yet on a 404, not that it failed", async () => {
    const user = userEvent.setup();
    const notFound = Object.assign(new Error("API error 404"), { status: 404 });
    render(<SummaryNote load={vi.fn().mockRejectedValue(notFound)} />);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    await waitFor(() =>
      expect(screen.getByTestId("summary-text")).toHaveTextContent(
        "No summary of the latest run yet."
      )
    );
  });

  it("reads an open summary again when it is rewritten", async () => {
    const user = userEvent.setup();
    const load = vi.fn().mockResolvedValueOnce("first").mockResolvedValueOnce("second");
    const { rerender } = render(<SummaryNote load={load} version={0} />);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    await waitFor(() => expect(screen.getByTestId("summary-text")).toHaveTextContent("first"));
    rerender(<SummaryNote load={load} version={1} />);
    await waitFor(() => expect(screen.getByTestId("summary-text")).toHaveTextContent("second"));
  });
});
