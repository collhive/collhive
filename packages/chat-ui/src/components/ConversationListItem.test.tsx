/**
 * Tests for ConversationListItem's persona chips: a read-only display of the conversation's selection,
 * replacing the plain message-count line with avatars + count. A
 * conversation with no persona selection (pre- "automatic" legacy) must
 * fall back to the plain message-count line unchanged.
 */
import type { ConversationSummary } from "@collhive/types";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import ConversationListItem from "./ConversationListItem";

function makeConversation(overrides: Partial<ConversationSummary>): ConversationSummary {
  return {
    id: "id",
    created_at: "2026-07-14T08:00:00Z",
    last_message_at: "2026-07-14T08:00:00Z",
    message_count: 4,
    title: "Design review with Dana",
    pinned: false,
    ...overrides,
  };
}

const noop = () => {};

describe("ConversationListItem — persona chips", () => {
  it("renders the plain message-count line for a legacy (no personas) conversation", () => {
    render(
      <ConversationListItem
        conversation={makeConversation({ personas: [] })}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );

    expect(screen.getByText("4 messages")).toBeInTheDocument();
  });

  it("renders the plain message-count line when personas is absent entirely (optional field)", () => {
    render(
      <ConversationListItem
        conversation={makeConversation({})}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );

    expect(screen.getByText("4 messages")).toBeInTheDocument();
  });

  it("renders persona initials + a '· N messages' line for a pinned (single-persona) conversation", () => {
    render(
      <ConversationListItem
        conversation={makeConversation({
          personas: [{ id: "p1", name: "Sales Ops", icon_url: null }],
        })}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );

    expect(screen.getByText("SO")).toBeInTheDocument();
    expect(screen.getByText("· 4 messages")).toBeInTheDocument();
    // The plain (non-chip) message-count line must NOT also render.
    expect(screen.queryByText("4 messages")).not.toBeInTheDocument();
  });

  it("renders one avatar per persona for a scoped (multi-persona) conversation", () => {
    render(
      <ConversationListItem
        conversation={makeConversation({
          personas: [
            { id: "p1", name: "Sales Ops", icon_url: null },
            { id: "p2", name: "Finance", icon_url: null },
          ],
        })}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );

    expect(screen.getByText("SO")).toBeInTheDocument();
    expect(screen.getByText("FI")).toBeInTheDocument();
  });

  // An `available: false`
  // chip (backing group disabled/ungranted since selection — the Supervisor
  // has already stopped routing to it) is dimmed, not shown identically to
  // a live one.
  it("dims a persona chip whose selection is no longer available", () => {
    render(
      <ConversationListItem
        conversation={makeConversation({
          personas: [
            { id: "p1", name: "Sales Ops", icon_url: null, available: false },
            { id: "p2", name: "Finance", icon_url: null, available: true },
          ],
        })}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );

    expect(screen.getByText("SO")).toHaveStyle({ opacity: "0.4" });
    expect(screen.getByText("FI")).toHaveStyle({ opacity: "1" });
  });
});

describe("ConversationListItem — rename", () => {
  function setup(onRename = vi.fn().mockResolvedValue(undefined), overrides = {}) {
    const onSelect = vi.fn();
    const onTogglePin = vi.fn();
    const onRequestDelete = vi.fn();
    render(
      <ConversationListItem
        conversation={makeConversation(overrides)}
        selected={false}
        onSelect={onSelect}
        onRequestDelete={onRequestDelete}
        onTogglePin={onTogglePin}
        onRename={onRename}
      />
    );
    return { onRename, onSelect, onTogglePin, onRequestDelete };
  }

  // fireEvent, not user.hover/click: user-event's pointer move fires a mouseout
  // without a relatedTarget, which collapses the row's hover state (and the
  // row actions with it) before the click lands.
  async function openEditor(_user: ReturnType<typeof userEvent.setup>) {
    fireEvent.mouseEnter(screen.getByText("Design review with Dana"));
    fireEvent.click(screen.getByRole("button", { name: "Rename conversation" }));
    return screen.getByRole("textbox", { name: "Conversation title" }) as HTMLInputElement;
  }

  it("the pencil opens a focused, fully selected field holding the title", async () => {
    const user = userEvent.setup();
    setup();
    const field = await openEditor(user);
    expect(field).toHaveFocus();
    expect(field.value).toBe("Design review with Dana");
    expect(field.selectionStart).toBe(0);
    expect(field.selectionEnd).toBe(field.value.length);
    expect(field.maxLength).toBe(200);
    expect(screen.queryByRole("button", { name: "Delete conversation" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pin conversation/i })).not.toBeInTheDocument();
  });

  it("Enter saves the trimmed title and closes the field", async () => {
    const user = userEvent.setup();
    const { onRename, onSelect } = setup();
    const field = await openEditor(user);
    await user.keyboard("  Quarterly plan  {Enter}");
    expect(onRename).toHaveBeenCalledExactlyOnceWith("Quarterly plan");
    await waitFor(() => expect(screen.queryByRole("textbox")).not.toBeInTheDocument());
    expect(field).not.toBeInTheDocument();
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("Escape cancels without saving", async () => {
    const user = userEvent.setup();
    const { onRename } = setup();
    await openEditor(user);
    await user.keyboard("Something else{Escape}");
    expect(onRename).not.toHaveBeenCalled();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.getByText("Design review with Dana")).toBeInTheDocument();
  });

  it("Save is disabled for empty or whitespace-only text and Enter does nothing", async () => {
    const user = userEvent.setup();
    const { onRename } = setup();
    await openEditor(user);
    await user.keyboard("   {Enter}");
    expect(screen.getByRole("button", { name: "Save name" })).toBeDisabled();
    expect(onRename).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toBeInTheDocument();
  });

  it("blur with no change cancels; blur with a change saves", async () => {
    const user = userEvent.setup();
    const { onRename } = setup();
    await openEditor(user);
    await user.tab();
    await user.tab();
    await user.tab();
    await waitFor(() => expect(screen.queryByRole("textbox")).not.toBeInTheDocument());
    expect(onRename).not.toHaveBeenCalled();

    await openEditor(user);
    await user.keyboard("Renamed");
    await user.click(document.body);
    await waitFor(() => expect(onRename).toHaveBeenCalledExactlyOnceWith("Renamed"));
  });

  it("after Enter-save focus returns to the row button and actions are not stuck", async () => {
    const user = userEvent.setup();
    const { onSelect } = setup();
    await openEditor(user);
    await user.keyboard("Quarterly plan{Enter}");
    await waitFor(() => expect(screen.queryByRole("textbox")).not.toBeInTheDocument());
    const rowButton = screen.getByRole("button", { name: /Design review with Dana/ });
    expect(rowButton).toHaveFocus();
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.mouseLeave(rowButton);
    rowButton.blur();
    expect(screen.queryByRole("button", { name: "Rename conversation" })).not.toBeInTheDocument();
  });

  it("after Esc-cancel focus returns to the row button and actions are not stuck", async () => {
    const user = userEvent.setup();
    setup();
    await openEditor(user);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("textbox")).not.toBeInTheDocument());
    const rowButton = screen.getByRole("button", { name: /Design review with Dana/ });
    expect(rowButton).toHaveFocus();
    fireEvent.mouseLeave(rowButton);
    rowButton.blur();
    expect(screen.queryByRole("button", { name: "Rename conversation" })).not.toBeInTheDocument();
  });

  it("mouse focus does not reveal the actions; they stay hover-only", () => {
    const original = Element.prototype.matches;
    const spy = vi.spyOn(Element.prototype, "matches").mockImplementation(function (
      this: Element,
      sel: string
    ) {
      return sel === ":focus-visible" ? false : original.call(this, sel);
    });
    try {
      setup();
      const rowButton = screen.getByRole("button", { name: /Design review with Dana/ });
      fireEvent.focus(rowButton);
      expect(screen.queryByRole("button", { name: "Rename conversation" })).not.toBeInTheDocument();
      fireEvent.mouseEnter(rowButton);
      expect(screen.getByRole("button", { name: "Rename conversation" })).toBeInTheDocument();
      fireEvent.mouseLeave(rowButton);
      expect(screen.queryByRole("button", { name: "Rename conversation" })).not.toBeInTheDocument();
    } finally {
      spy.mockRestore();
    }
  });

  it("a refused save keeps the field open with an inline error", async () => {
    const user = userEvent.setup();
    const onRename = vi.fn().mockRejectedValue(new Error("422"));
    setup(onRename);
    await openEditor(user);
    await user.keyboard("Nope{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't rename");
    expect(screen.getByRole("textbox")).toHaveValue("Nope");
    expect(screen.getByRole("textbox")).toHaveFocus();
  });

  it("an untitled conversation starts with an empty field", async () => {
    setup(undefined, { title: null });
    fireEvent.mouseEnter(screen.getByText(/Conversation from/));
    fireEvent.click(screen.getByRole("button", { name: "Rename conversation" }));
    expect(screen.getByRole("textbox")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Save name" })).toBeDisabled();
  });

  it("the pencil is reachable by keyboard focus without hovering", async () => {
    const user = userEvent.setup();
    setup();
    await user.tab();
    await user.tab();
    await user.tab();
    expect(screen.getByRole("button", { name: "Rename conversation" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("textbox")).toHaveFocus();
  });
});

describe("ConversationListItem — branch breadcrumb", () => {
  function row(overrides: Partial<ConversationSummary>) {
    render(
      <ConversationListItem
        conversation={makeConversation(overrides)}
        selected={false}
        onSelect={noop}
        onRequestDelete={noop}
        onTogglePin={noop}
        onRename={() => Promise.resolve()}
      />
    );
  }

  it("names the conversation an answer was branched from, by its current title", () => {
    row({
      branched_from_conversation_id: "src",
      branched_from_conversation_title: "Quarterly plan",
    });
    expect(screen.getByText("Branched from Quarterly plan")).toBeInTheDocument();
  });

  it("still says it when the source has no title", () => {
    row({ branched_from_conversation_id: "src", branched_from_conversation_title: null });
    expect(screen.getByText("Branched from an untitled conversation")).toBeInTheDocument();
  });

  it("shows nothing once the source conversation is gone", () => {
    row({ branched_from_conversation_id: null, branched_from_conversation_title: null });
    expect(screen.queryByText(/Branched from/)).toBeNull();
  });

  it("an automation run's breadcrumb is unchanged", () => {
    row({ branched_from_automation_id: "a", branched_from_automation_name: "Daily Digest" });
    expect(screen.getByText("Branched from Daily Digest")).toBeInTheDocument();
  });
});
