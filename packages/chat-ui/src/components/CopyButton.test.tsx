/**
 * Tests for CopyButton — renders with the correct aria-label and calls clipboard API on click.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import CopyButton from "./CopyButton";

describe("CopyButton", () => {
  beforeEach(() => {
    // Provide a minimal clipboard mock in jsdom.
    Object.assign(navigator, {
      clipboard: {
        writeText: vi.fn().mockResolvedValue(undefined),
      },
    });
  });

  it("renders a button with the default aria-label 'Copy'", () => {
    render(<CopyButton getText={() => "hello"} />);
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });

  it("renders a button with a custom aria-label", () => {
    render(<CopyButton getText={() => "hello"} title="Copy response" />);
    expect(screen.getByRole("button", { name: "Copy response" })).toBeInTheDocument();
  });

  it("calls navigator.clipboard.writeText with the text returned by getText()", async () => {
    const getText = vi.fn().mockReturnValue("copied text");
    render(<CopyButton getText={getText} />);

    await userEvent.click(screen.getByRole("button"));

    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("copied text");
  });
});
