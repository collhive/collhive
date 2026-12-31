/**
 * Tests for Combobox's fixed-position list: it closes when the input scrolls out of view, and opens above the input when there is no
 * room below.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Combobox } from "./Combobox";

const OPTIONS = [
  { value: "a", label: "Alpha" },
  { value: "b", label: "Beta" },
];

function renderBox() {
  return render(<Combobox value="" onChange={() => {}} options={OPTIONS} />);
}

afterEach(() => vi.restoreAllMocks());

describe("Combobox list placement", () => {
  it("stays open while the input is still visible after a scroll, closes when it scrolls out of view", () => {
    let top = 100;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      () => ({ top, bottom: top + 40, left: 10, right: 210, width: 200, height: 40 }) as DOMRect
    );
    renderBox();
    fireEvent.focus(screen.getByRole("combobox"));
    top = 84; // the browser scrolled the frame 16px to show the focused input
    fireEvent.scroll(document);
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    top = -300;
    fireEvent.scroll(document);
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("opens below the input when there is room", () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      top: 100,
      bottom: 140,
      left: 10,
      right: 210,
      width: 200,
      height: 40,
    } as DOMRect);
    renderBox();
    fireEvent.focus(screen.getByRole("combobox"));
    const style = screen.getByRole("listbox").style;
    expect(style.top).toBe("144px");
    expect(style.bottom).toBe("");
  });

  it("flips above the input when there is no room below and more above", () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      top: window.innerHeight - 60,
      bottom: window.innerHeight - 20,
      left: 10,
      right: 210,
      width: 200,
      height: 40,
    } as DOMRect);
    renderBox();
    fireEvent.focus(screen.getByRole("combobox"));
    const style = screen.getByRole("listbox").style;
    expect(style.top).toBe("");
    expect(style.bottom).toBe("64px");
  });
});
