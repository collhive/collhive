/**
 * The conversation row's ⋯ menu follows the menu-button
 * pattern: focus moves to the first item on open, Arrow/Home/End move between
 * items, Escape or a choice returns focus to the trigger, and the trigger's
 * aria-haspopup / aria-expanded say what it is.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import ConversationMenu from "./ConversationMenu";

function setup(onUsage = vi.fn(), onOther = vi.fn()) {
  render(
    <ConversationMenu
      right={0}
      items={[
        { label: "Usage", onSelect: onUsage },
        { label: "Other", onSelect: onOther },
      ]}
    />
  );
  return {
    trigger: screen.getByRole("button", { name: "Conversation options" }),
    onUsage,
    onOther,
  };
}

describe("ConversationMenu", () => {
  it("declares itself a menu button and reflects its state", async () => {
    const { trigger } = setup();
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "false");
  });

  it("focuses the first item on open", async () => {
    const { trigger } = setup();
    await userEvent.click(trigger);
    expect(screen.getByRole("menuitem", { name: "Usage" })).toHaveFocus();
  });

  it("Escape closes it and returns focus to the trigger", async () => {
    const { trigger } = setup();
    await userEvent.click(trigger);
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it("choosing an item closes it, runs it and returns focus to the trigger", async () => {
    const { trigger, onUsage } = setup();
    await userEvent.click(trigger);
    await userEvent.keyboard("{Enter}");
    expect(onUsage).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it("opens with ArrowDown from the trigger; Arrow keys wrap, Home and End jump", async () => {
    const { trigger } = setup();
    trigger.focus();
    await userEvent.keyboard("{ArrowDown}");
    const usage = screen.getByRole("menuitem", { name: "Usage" });
    const other = screen.getByRole("menuitem", { name: "Other" });
    expect(usage).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(other).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(usage).toHaveFocus(); // wraps
    await userEvent.keyboard("{ArrowUp}");
    expect(other).toHaveFocus(); // wraps back
    await userEvent.keyboard("{Home}");
    expect(usage).toHaveFocus();
    await userEvent.keyboard("{End}");
    expect(other).toHaveFocus();
  });

  it("the second item runs its own action", async () => {
    const { trigger, onOther, onUsage } = setup();
    await userEvent.click(trigger);
    await userEvent.keyboard("{ArrowDown}{Enter}");
    expect(onOther).toHaveBeenCalledTimes(1);
    expect(onUsage).not.toHaveBeenCalled();
  });

  it("Tab closes the menu", async () => {
    setup();
    await userEvent.click(screen.getByRole("button", { name: "Conversation options" }));
    await userEvent.tab();
    expect(screen.queryByRole("menu")).toBeNull();
  });
});
