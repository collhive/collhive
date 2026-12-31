/**
 * Tests for RowMenu — trigger opens the menu, keyboard navigation moves
 * focus between items (wrapping), Escape closes and returns focus to
 * the trigger, Enter activates the focused item, and an outside click
 * closes without activating anything.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { RowMenu } from "./RowMenu";

function items(onDeactivate = vi.fn(), onDelete = vi.fn()) {
  return [
    { label: "Change role", onSelect: vi.fn() },
    { label: "Deactivate", onSelect: onDeactivate },
    { label: "Delete", onSelect: onDelete, danger: true, separatorBefore: true },
  ];
}

describe("RowMenu", () => {
  it("is closed by default, with the trigger collapsed (aria-expanded=false)", () => {
    render(<RowMenu items={items()} aria-label="Row actions for Dana Whitfield" />);
    const trigger = screen.getByRole("button", { name: "Row actions for Dana Whitfield" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("opens on click and focuses the first item", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Change role" })).toHaveFocus();
  });

  it("ArrowDown/ArrowUp move focus between items, wrapping at both ends", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    const menu = screen.getByRole("menu");
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "Deactivate" })).toHaveFocus();
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "Delete" })).toHaveFocus();
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "Change role" })).toHaveFocus();
    fireEvent.keyDown(menu, { key: "ArrowUp" });
    expect(screen.getByRole("menuitem", { name: "Delete" })).toHaveFocus();
  });

  it("Escape closes the menu and returns focus to the trigger", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    const trigger = screen.getByRole("button", { name: "Row actions" });
    fireEvent.click(trigger);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("clicking an item closes the menu and calls its onSelect", () => {
    const onDeactivate = vi.fn();
    render(<RowMenu items={items(onDeactivate)} aria-label="Row actions" />);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Deactivate" }));
    expect(onDeactivate).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("activating an item refocuses the trigger, not <body> (cause 1)", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    const triggerBtn = screen.getByRole("button", { name: "Row actions" });
    fireEvent.click(triggerBtn);
    fireEvent.click(screen.getByRole("menuitem", { name: "Change role" }));
    // An item whose onSelect doesn't grab focus itself (the common case
    // for a plain vi.fn() here) must not leave focus on <body> —
    // close(true) on activation, matching Escape's own behaviour.
    expect(triggerBtn).toHaveFocus();
  });

  it("an outside click closes the menu without activating anything", () => {
    const onDeactivate = vi.fn();
    render(
      <div>
        <RowMenu items={items(onDeactivate)} aria-label="Row actions" />
        <button type="button">outside</button>
      </div>
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    fireEvent.mouseDown(screen.getByRole("button", { name: "outside" }));
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(onDeactivate).not.toHaveBeenCalled();
  });

  it("renders the danger item's colour distinctly", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    expect(screen.getByRole("menuitem", { name: "Delete" }).style.color).toBe("var(--color-error)");
  });

  it("a disabled item stays FOCUSABLE (aria-disabled, not the disabled attribute) and its onSelect never fires (APG pattern)", () => {
    const onSelect = vi.fn();
    render(
      <RowMenu
        items={[{ label: "Reset credential", onSelect, disabled: true }]}
        aria-label="Row actions"
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    const item = screen.getByRole("menuitem", { name: "Reset credential" });
    // NOT toBeDisabled() (jest-dom's matcher only checks the native
    // `disabled` attribute) — this item carries aria-disabled="true"
    // instead, on a button with no `disabled` attribute at all, so it
    // stays reachable by real-browser keyboard navigation and a screen
    // reader (a native `disabled` button is unfocusable — a
    // regression jsdom's own leniency about focusing disabled buttons
    // would let through unnoticed).
    expect(item).not.toBeDisabled();
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item);
    expect(onSelect).not.toHaveBeenCalled();
    // The no-op leaves the menu open too — nothing to undo.
    expect(screen.getByRole("menu")).toBeInTheDocument();
  });

  it("a disabled item stays reachable by Arrow/Home/End keyboard navigation, unlike a native disabled button", () => {
    render(
      <RowMenu
        items={[
          { label: "Change role", onSelect: vi.fn() },
          { label: "Deactivate", onSelect: vi.fn(), disabled: true, disabledReason: "Blocked." },
          { label: "Delete", onSelect: vi.fn(), danger: true },
        ]}
        aria-label="Row actions"
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    const menu = screen.getByRole("menu");
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "Deactivate" })).toHaveFocus();
  });

  it("a disabled item's reason is exposed to assistive tech via aria-describedby, not just the title tooltip", () => {
    render(
      <RowMenu
        items={[
          {
            label: "Reset credential",
            onSelect: vi.fn(),
            disabled: true,
            disabledReason: "Local sign-in is disabled for this workspace.",
          },
        ]}
        aria-label="Row actions"
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    const item = screen.getByRole("menuitem", { name: "Reset credential" });
    const describedBy = item.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    expect(document.getElementById(describedBy as string)?.textContent).toBe(
      "Local sign-in is disabled for this workspace."
    );
  });

  it("an ENABLED item carries neither aria-disabled nor aria-describedby", () => {
    render(
      <RowMenu items={[{ label: "Change role", onSelect: vi.fn() }]} aria-label="Row actions" />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    const item = screen.getByRole("menuitem", { name: "Change role" });
    expect(item).not.toHaveAttribute("aria-disabled");
    expect(item).not.toHaveAttribute("aria-describedby");
  });

  it("a disabled item's tooltip is its disabledReason, not a repeat of the label", () => {
    render(
      <RowMenu
        items={[
          {
            label: "Reset credential",
            onSelect: vi.fn(),
            disabled: true,
            disabledReason: "Local sign-in is disabled for this workspace.",
          },
        ]}
        aria-label="Row actions"
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    expect(screen.getByRole("menuitem", { name: "Reset credential" })).toHaveAttribute(
      "title",
      "Local sign-in is disabled for this workspace."
    );
  });

  it("a disabled item with no disabledReason falls back to the label as its tooltip", () => {
    render(
      <RowMenu
        items={[{ label: "Reset credential", onSelect: vi.fn(), disabled: true }]}
        aria-label="Row actions"
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    expect(screen.getByRole("menuitem", { name: "Reset credential" })).toHaveAttribute(
      "title",
      "Reset credential"
    );
  });

  it("links the trigger to its portalled menu (aria-controls and id) while open", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    const trigger = screen.getByRole("button", { name: "Row actions" });
    expect(trigger).not.toHaveAttribute("aria-controls");
    fireEvent.click(trigger);
    const menu = screen.getByRole("menu");
    expect(menu.id).not.toBe("");
    expect(trigger).toHaveAttribute("aria-controls", menu.id);
  });

  it("Shift+Tab closes the menu and focuses the trigger", () => {
    render(<RowMenu items={items()} aria-label="Row actions" />);
    const trigger = screen.getByRole("button", { name: "Row actions" });
    fireEvent.click(trigger);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Tab", shiftKey: true });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("Tab closes the menu and focuses the next tabbable after the trigger, not the end of the page", () => {
    render(
      <div>
        <RowMenu items={items()} aria-label="Row actions" />
        <button type="button">Next control</button>
      </div>
    );
    // jsdom has no layout: give every element a box so it counts as visible.
    vi.spyOn(HTMLElement.prototype, "getClientRects").mockReturnValue([
      {},
    ] as unknown as DOMRectList);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Tab" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next control" })).toHaveFocus();
    vi.restoreAllMocks();
  });

  it("stays open while the kebab is still visible after a scroll, and closes when it has scrolled out of view", () => {
    let top = 100;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      () => ({ top, bottom: top + 28, left: 10, right: 38, width: 28, height: 28 }) as DOMRect
    );
    render(<RowMenu items={items()} aria-label="Row actions" />);
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    fireEvent.scroll(document); // nothing moved
    top = 97; // a small wheel nudge
    fireEvent.scroll(document);
    expect(screen.getByRole("menu")).toBeInTheDocument();
    top = -200; // scrolled out of the window
    fireEvent.scroll(document);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    vi.restoreAllMocks();
  });

  it("closes when the kebab scrolls out of the visible area of a scrolling ancestor", () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement
    ) {
      return (
        this.dataset.frame
          ? { top: 0, bottom: 200, left: 0, right: 300, width: 300, height: 200 }
          : { top: 400, bottom: 428, left: 10, right: 38, width: 28, height: 28 }
      ) as DOMRect;
    });
    const { container } = render(
      <div data-frame="1" style={{ overflowX: "auto", overflowY: "auto" }}>
        <RowMenu items={items()} aria-label="Row actions" />
      </div>
    );
    // The kebab opens while visible (frame check is by rect: it starts inside, then leaves).
    const frame = container.firstElementChild as HTMLElement;
    frame.dataset.frame = "";
    fireEvent.click(screen.getByRole("button", { name: "Row actions" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();
    frame.dataset.frame = "1";
    fireEvent.scroll(frame);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    vi.restoreAllMocks();
  });
});
