/**
 * Tests for Combobox's fixed-position list: it closes when anything outside it scrolls
 * (the list would float away from the input), and opens above the input when there is no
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
  it("closes when a scroll moves the input, not on a scroll inside the list or one that leaves it in place", () => {
    let top = 100;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      () => ({ top, bottom: top + 40, left: 10, right: 210, width: 200, height: 40 }) as DOMRect
    );
    renderBox();
    fireEvent.focus(screen.getByRole("combobox"));
    fireEvent.scroll(screen.getByRole("listbox"));
    fireEvent.scroll(document);
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    top = 50;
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
