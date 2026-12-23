/**
 * The ⋯ menu under each message, in the real MessageBubble: Copy on both sides
 * (the raw Markdown of an answer, the whole visible answer of a consult, the
 * user's own text), Branch only under a stored, finished answer, and no menu
 * where there is nothing to copy or no bubble.
 */
import type { Turn } from "@collhive/chat-core";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "What is **due**?",
    traceEvents: [],
    responseText: "Two items:\n\n- **A**\n- B",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    messageId: "answer-1",
    ...over,
  };
}

function renderBubble(t: Turn, onBranch: ((id: string) => Promise<string | undefined>) | null) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onBranch={onBranch ?? undefined}
    />
  );
}

const branch = () => vi.fn().mockResolvedValue(undefined);

async function items(menu: HTMLElement): Promise<string[]> {
  await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
  const names = screen.getAllByRole("menuitem").map((i) => i.textContent ?? "");
  await userEvent.keyboard("{Escape}");
  return names;
}

describe("MessageBubble — message menus", () => {
  let writeText: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
  });

  it("gives the user's message Copy alone and the answer Copy and Branch", async () => {
    renderBubble(turn(), branch());
    expect(await items(screen.getByTestId("user-message-menu"))).toEqual(["Copy"]);
    expect(await items(screen.getByTestId("answer-menu"))).toEqual(["Copy", "Branch"]);
  });

  it("copies the user's text as typed", async () => {
    renderBubble(turn(), branch());
    const menu = screen.getByTestId("user-message-menu");
    await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith("What is **due**?");
  });

  it("copies the answer's raw Markdown, not the rendered text", async () => {
    renderBubble(turn(), branch());
    const menu = screen.getByTestId("answer-menu");
    await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith("Two items:\n\n- **A**\n- B");
  });

  it("copies the whole visible answer of a consult, before and after the handoff", async () => {
    const pre = "Let me check with Finance. ";
    const post = "They say it is **outstanding**.";
    renderBubble(
      turn({
        responseText: pre + post,
        consult: {
          personaName: "Finance",
          personaId: "p",
          skillId: "s",
          status: "success",
          toolCalls: 1,
          splitAt: pre.length,
        },
      }),
      branch()
    );
    // One menu for the answer, under the post-consult bubble.
    const menu = screen.getByTestId("answer-menu");
    await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(pre + post);
  });

  it("branches under the stored answer's id", async () => {
    const onBranch = branch();
    renderBubble(turn(), onBranch);
    const menu = screen.getByTestId("answer-menu");
    await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Branch" }));
    expect(onBranch).toHaveBeenCalledWith("answer-1");
  });

  it("leaves Copy out of what cannot be read, and a user menu out of a turn with no user text", () => {
    renderBubble(turn({ userUnreadable: true, responseUnreadable: true, responseText: "" }), null);
    expect(screen.queryByTestId("user-message-menu")).toBeNull();
    expect(screen.queryByTestId("answer-menu")).toBeNull();
  });

  it("an unreadable answer keeps Branch alone", async () => {
    renderBubble(turn({ responseUnreadable: true, responseText: "" }), branch());
    expect(await items(screen.getByTestId("answer-menu"))).toEqual(["Branch"]);
  });

  it("has no user menu where there is no user bubble (a delivery thread, a retry)", () => {
    const { unmount } = renderBubble(turn({ userText: "" }), branch());
    expect(screen.queryByTestId("user-message-menu")).toBeNull();
    expect(screen.getByTestId("answer-menu")).toBeInTheDocument();
    unmount();
    renderBubble(turn({ isRetry: true }), branch());
    expect(screen.queryByTestId("user-message-menu")).toBeNull();
  });

  it("offers no Branch without a stored answer, on a clarifying question or a delivery", async () => {
    for (const over of [
      { messageId: null },
      { isClarification: true },
      { automationRunId: "run-1" },
    ]) {
      const { unmount } = renderBubble(turn(over), branch());
      expect(await items(screen.getByTestId("answer-menu"))).toEqual(["Copy"]);
      unmount();
    }
  });

  it("offers no Branch when the screen passes none", async () => {
    renderBubble(turn(), null);
    expect(await items(screen.getByTestId("answer-menu"))).toEqual(["Copy"]);
  });

  it("has no answer menu while the answer is written, failed, stopped or still running elsewhere", () => {
    for (const over of [
      { status: "pending" as const },
      { status: "error" as const, errorDetail: "Boom", responseText: "" },
      { status: "error" as const, errorDetail: "Stopped", stopped: true, responseText: "" },
      { stillRunning: true },
      { lastSeenAlive: { running: false, ageMs: 1000, readAt: 0 } },
    ]) {
      const { unmount } = renderBubble(turn(over), branch());
      expect(screen.queryByTestId("answer-menu")).toBeNull();
      unmount();
    }
  });

  it("sits beside the usage line on the answer's bottom line", () => {
    renderBubble(
      turn({
        usage: {
          input_tokens: 10,
          output_tokens: 5,
          total_tokens: 15,
          tokens_partial: false,
          cost_usd: null,
          cost_partial: null,
          models: ["opus 4"],
        },
      }),
      branch()
    );
    const menu = screen.getByTestId("answer-menu");
    const usage = screen.getByTestId("usage-line");
    expect(menu.parentElement).toBe(usage.parentElement);
  });
});

describe("MessageBubble — a copied answer's persona badge", () => {
  it("draws the badge of the persona a branch carried over", () => {
    renderBubble(
      turn({ persona: { name: "Finance", iconUrl: null, description: null } }),
      branch()
    );
    expect(screen.getByText("Finance")).toBeInTheDocument();
  });
});
