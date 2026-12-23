/**
 * The ⋯ menu on a message's bottom line: it follows the conversation menu's
 * pattern (menu button, focus on the first item, Arrow/Home/End, Escape back to
 * the trigger), fades in when the pointer is over the message or focus is inside
 * it, copies through `copyText`, and confirms like `CopyButton`.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import MessageMenu from "./MessageMenu";

function setup(props: Partial<React.ComponentProps<typeof MessageMenu>> = {}) {
  render(
    <div data-message-group data-testid="group">
      <button type="button">before</button>
      <MessageMenu copy="raw **markdown**" align="start" testId="answer-menu" {...props} />
    </div>
  );
  return {
    group: screen.getByTestId("group"),
    trigger: screen.getByRole("button", { name: "Message options" }),
  };
}

describe("MessageMenu", () => {
  let writeText: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
  });

  it("is a menu button with Copy and Branch, focus on Copy when it opens", async () => {
    const { trigger } = setup({ onBranch: vi.fn().mockResolvedValue(undefined) });
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("menu", { name: "Message options" })).toBeInTheDocument();
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Copy", "Branch"]);
    expect(screen.getByRole("menuitem", { name: "Copy" })).toHaveFocus();
  });

  it("moves with Arrow, Home and End, wrapping, and Escape returns to the trigger", async () => {
    const { trigger } = setup({ onBranch: vi.fn().mockResolvedValue(undefined) });
    await userEvent.click(trigger);
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getByRole("menuitem", { name: "Branch" })).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getByRole("menuitem", { name: "Copy" })).toHaveFocus();
    await userEvent.keyboard("{ArrowUp}");
    expect(screen.getByRole("menuitem", { name: "Branch" })).toHaveFocus();
    await userEvent.keyboard("{Home}");
    expect(screen.getByRole("menuitem", { name: "Copy" })).toHaveFocus();
    await userEvent.keyboard("{End}");
    expect(screen.getByRole("menuitem", { name: "Branch" })).toHaveFocus();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it("opens from the trigger with ArrowDown", async () => {
    const { trigger } = setup();
    trigger.focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getByRole("menu")).toBeInTheDocument();
  });

  it("is faded out until the pointer is over the message or focus is inside it", async () => {
    const { group, trigger } = setup();
    expect(trigger.style.opacity).toBe("0");
    await userEvent.hover(group);
    expect(trigger.style.opacity).toBe("1");
    await userEvent.unhover(group);
    expect(trigger.style.opacity).toBe("0");
    // Tab reaches it while it is faded out, and focus inside the message shows it.
    await userEvent.tab();
    await userEvent.tab();
    expect(trigger).toHaveFocus();
    expect(trigger.style.opacity).toBe("1");
    await userEvent.tab();
    expect(trigger.style.opacity).toBe("0");
  });

  it("stays shown when the pointer leaves while keyboard focus is inside the message", async () => {
    const { group, trigger } = setup();
    await userEvent.hover(group);
    trigger.focus();
    await userEvent.unhover(group);
    expect(trigger.style.opacity).toBe("1");
    await userEvent.tab();
    expect(trigger.style.opacity).toBe("0");
  });

  it("stays shown while its menu is open", async () => {
    const { group, trigger } = setup();
    await userEvent.hover(group);
    await userEvent.click(trigger);
    await userEvent.unhover(group);
    expect(trigger.style.opacity).toBe("1");
  });

  it("copies the text through the clipboard and confirms with a check for a moment", async () => {
    const { trigger } = setup();
    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole("menuitem", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith("raw **markdown**");
    await waitFor(() => expect(screen.getByTestId("copy-status")).toHaveTextContent("Copied"));
    expect(trigger.querySelector("svg.lucide-check")).not.toBeNull();
    expect(trigger.style.color).toBe("var(--color-ok)");
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("does not confirm a copy the clipboard refused", async () => {
    writeText.mockRejectedValue(new Error("denied"));
    const { trigger } = setup();
    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole("menuitem", { name: "Copy" }));
    await waitFor(() => expect(writeText).toHaveBeenCalled());
    expect(screen.getByTestId("copy-status")).toHaveTextContent("");
    expect(trigger.querySelector("svg.lucide-check")).toBeNull();
  });

  it("leaves Copy out when nothing readable is there, keeping Branch", async () => {
    const { trigger } = setup({ copy: null, onBranch: vi.fn().mockResolvedValue(undefined) });
    await userEvent.click(trigger);
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Branch"]);
  });

  it("renders nothing with neither item", () => {
    render(<MessageMenu copy={null} align="end" testId="x" />);
    expect(screen.queryByTestId("x")).toBeNull();
  });

  it("runs Branch once and shows why when it failed", async () => {
    const onBranch = vi.fn().mockResolvedValue("Could not branch this answer.");
    const { trigger } = setup({ onBranch });
    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole("menuitem", { name: "Branch" }));
    expect(onBranch).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not branch this answer.");
  });
});
