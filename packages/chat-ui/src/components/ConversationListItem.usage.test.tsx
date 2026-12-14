/**
 * The conversation row's ⋯ menu with its "Usage" entry. The entry
 * exists only for a user the server lets see usage (ChatScreen provides that).
 */
import type { ConversationSummary } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import ConversationListItem from "./ConversationListItem";
import { ConversationUsageContext } from "./conversationUsageContext";

const conversation: ConversationSummary = {
  id: "c1",
  created_at: "2026-10-29T08:00:00Z",
  last_message_at: "2026-10-29T08:00:00Z",
  message_count: 2,
  title: "Q3 plan",
  pinned: false,
};

function row(openUsage: ((id: string) => void) | null) {
  return render(
    <ConversationUsageContext.Provider value={openUsage ? { open: openUsage } : null}>
      <ConversationListItem
        conversation={conversation}
        selected={false}
        onSelect={() => {}}
        onRequestDelete={() => {}}
        onTogglePin={() => {}}
        onRename={() => Promise.resolve()}
      />
    </ConversationUsageContext.Provider>
  );
}

describe("ConversationListItem - Usage menu", () => {
  it("has no ⋯ menu when the user may see no usage", async () => {
    row(null);
    await userEvent.hover(screen.getByText("Q3 plan"));
    expect(screen.queryByRole("button", { name: "Conversation options" })).toBeNull();
  });

  it("opens a menu with Usage and asks to open that conversation's usage", async () => {
    const open = vi.fn();
    row(open);
    await userEvent.hover(screen.getByText("Q3 plan"));
    await userEvent.click(screen.getByRole("button", { name: "Conversation options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Usage" }));
    expect(open).toHaveBeenCalledWith("c1");
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("closes the menu on Escape", async () => {
    row(vi.fn());
    await userEvent.hover(screen.getByText("Q3 plan"));
    await userEvent.click(screen.getByRole("button", { name: "Conversation options" }));
    expect(screen.getByRole("menu")).toBeTruthy();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).toBeNull();
  });
});
