import type { createClient } from "@collhive/api-client";
import type { ConversationSummary } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useConversations } from "./useConversations";

function conv(id: string, title: string | null): ConversationSummary {
  return {
    id,
    created_at: "2026-10-01T00:00:00Z",
    last_message_at: "2026-10-01T00:00:00Z",
    message_count: 2,
    title,
    pinned: false,
  };
}

function fakeClient(patch: (id: string, body: { title?: string | null }) => Promise<unknown>) {
  return {
    listConversations: vi.fn().mockResolvedValue([conv("a", "Old"), conv("b", "Other")]),
    patchConversation: vi.fn(patch),
  } as unknown as ReturnType<typeof createClient>;
}

describe("useConversations.rename", () => {
  it("shows the new title at once, keeps it on success and bumps the version", async () => {
    let release: (v: unknown) => void = () => {};
    const client = fakeClient(
      () =>
        new Promise((resolve) => {
          release = resolve;
        })
    );
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    const before = result.current.version;

    let done: Promise<void> = Promise.resolve();
    act(() => {
      done = result.current.rename("a", "New name");
    });
    expect(result.current.conversations.find((c) => c.id === "a")?.title).toBe("New name");
    expect(result.current.conversations.find((c) => c.id === "b")?.title).toBe("Other");

    await act(async () => {
      release(conv("a", "New name"));
      await done;
    });
    expect(client.patchConversation).toHaveBeenCalledWith("a", { title: "New name" });
    expect(result.current.conversations.find((c) => c.id === "a")?.title).toBe("New name");
    expect(result.current.version).toBeGreaterThan(before);
  });

  it("rolls the title back and rethrows when the server refuses", async () => {
    const client = fakeClient(() => Promise.reject(new Error("422")));
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));

    await act(async () => {
      await expect(result.current.rename("a", "Nope")).rejects.toThrow("422");
    });
    expect(result.current.conversations.find((c) => c.id === "a")?.title).toBe("Old");
  });
});
