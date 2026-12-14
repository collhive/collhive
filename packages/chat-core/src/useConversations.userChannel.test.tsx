import type { createClient } from "@collhive/api-client";
import type { ConversationGroup, ConversationSummary } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useConversationGroups } from "./useConversationGroups";
import { useConversations } from "./useConversations";

function conv(id: string, over: Partial<ConversationSummary> = {}): ConversationSummary {
  return {
    id,
    created_at: "2026-10-01T00:00:00Z",
    last_message_at: "2026-10-01T00:00:00Z",
    message_count: 2,
    title: id,
    pinned: false,
    ...over,
  };
}

const GROUP: ConversationGroup = {
  key: "other",
  kind: "other",
  name: "Other conversations",
  persona_ids: [],
  total: 2,
  deletable_count: 2,
  conversations: [conv("a", { activity: "ready" }), conv("b")],
  next_cursor: null,
};

function fakeClient() {
  return {
    listConversations: vi
      .fn()
      .mockResolvedValue([conv("a", { activity: "ready" }), conv("b", { activity: "busy" })]),
    listConversationGroups: vi.fn().mockResolvedValue([GROUP]),
  } as unknown as ReturnType<typeof createClient>;
}

describe("useConversations.applyUserChannelFrame", () => {
  it("shows the dot a frame sets and clears an end dot when seen elsewhere", async () => {
    const client = fakeClient();
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    expect(result.current.conversations.map((c) => c.activity)).toEqual(["ready", "busy"]);

    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_activity",
        conversation_id: "b",
        activity: "needs_input",
      })
    );
    expect(result.current.conversations[1].activity).toBe("needs_input");

    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_seen", conversation_id: "a" })
    );
    expect(result.current.conversations[0].activity).toBeNull();
    // A waiting dot is not cleared by being seen.
    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_seen", conversation_id: "b" })
    );
    expect(result.current.conversations[1].activity).toBe("needs_input");
  });

  it("retitles, removes (moving the version) and refetches for a conversation added elsewhere", async () => {
    const client = fakeClient();
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));

    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_renamed",
        conversation_id: "a",
        title: "Renamed",
      })
    );
    expect(result.current.conversations[0].title).toBe("Renamed");

    const version = result.current.version;
    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_deleted", conversation_id: "a" })
    );
    expect(result.current.conversations.map((c) => c.id)).toEqual(["b"]);
    expect(result.current.version).toBeGreaterThan(version);

    const calls = (client.listConversations as ReturnType<typeof vi.fn>).mock.calls.length;
    await act(async () => {
      result.current.applyUserChannelFrame({ type: "conversation_added", conversation_id: "n" });
    });
    await waitFor(() =>
      expect((client.listConversations as ReturnType<typeof vi.fn>).mock.calls.length).toBe(
        calls + 1
      )
    );
  });
});

describe("useConversationGroups.applyUserChannelFrame", () => {
  it("applies the frames to the rows of every group", async () => {
    const client = fakeClient();
    const { result } = renderHook(() => useConversationGroups(client));
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    const rows = () => result.current.groups[0].conversations;

    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_activity",
        conversation_id: "b",
        activity: "failed",
      })
    );
    expect(rows().map((c) => c.activity ?? null)).toEqual(["ready", "failed"]);

    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_seen", conversation_id: "b" })
    );
    expect(rows().map((c) => c.activity ?? null)).toEqual(["ready", null]);

    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_title_updated",
        conversation_id: "a",
        title: "Generated",
      })
    );
    expect(rows()[0].title).toBe("Generated");

    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_deleted", conversation_id: "a" })
    );
    expect(rows().map((c) => c.id)).toEqual(["b"]);
    act(() =>
      result.current.applyUserChannelFrame({ type: "conversation_deleted", conversation_id: "b" })
    );
    // A group that emptied out is gone.
    expect(result.current.groups).toEqual([]);
  });
});

describe("frames around a refetch", () => {
  function gated() {
    let release: (rows: ConversationSummary[]) => void = () => {};
    const response = new Promise<ConversationSummary[]>((resolve) => {
      release = resolve;
    });
    return { response, release };
  }

  it("a busy frame for a conversation the list did not hold yet survives the refetch that adds it", async () => {
    const second = gated();
    const listConversations = vi
      .fn()
      .mockResolvedValueOnce([conv("a")])
      .mockReturnValueOnce(second.response);
    const client = { listConversations } as unknown as ReturnType<typeof createClient>;
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(1));

    await act(async () => {
      result.current.applyUserChannelFrame({ type: "conversation_added", conversation_id: "n" });
    });
    // The dot arrives before the list that holds the new row.
    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_activity",
        conversation_id: "n",
        activity: "busy",
      })
    );
    await act(async () => {
      second.release([conv("n"), conv("a")]);
    });
    await waitFor(() => expect(result.current.conversations).toHaveLength(2));
    expect(result.current.conversations.find((c) => c.id === "n")?.activity).toBe("busy");
  });

  it("a response read before newer frames does not overwrite them", async () => {
    const second = gated();
    const listConversations = vi
      .fn()
      .mockResolvedValueOnce([conv("a", { activity: "busy" })])
      .mockReturnValueOnce(second.response);
    const client = { listConversations } as unknown as ReturnType<typeof createClient>;
    const { result } = renderHook(() => useConversations(client));
    await waitFor(() => expect(result.current.conversations).toHaveLength(1));

    let refetching: Promise<void> = Promise.resolve();
    act(() => {
      refetching = result.current.refetch();
    });
    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_activity",
        conversation_id: "a",
        activity: "ready",
      })
    );
    await act(async () => {
      second.release([conv("a", { activity: "busy" })]); // read before the end
      await refetching;
    });
    expect(result.current.conversations[0].activity).toBe("ready");
  });

  it("the groups keep a frame that arrived while their refetch was in flight", async () => {
    const second = gated();
    const groupsResponse = second.response.then((rows) => [{ ...GROUP, conversations: rows }]);
    const listConversationGroups = vi
      .fn()
      .mockResolvedValueOnce([GROUP])
      .mockReturnValueOnce(groupsResponse);
    const client = { listConversationGroups } as unknown as ReturnType<typeof createClient>;
    const { result, rerender } = renderHook(({ v }) => useConversationGroups(client, v), {
      initialProps: { v: 0 },
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    rerender({ v: 1 }); // the refetch starts
    act(() =>
      result.current.applyUserChannelFrame({
        type: "conversation_activity",
        conversation_id: "b",
        activity: "needs_input",
      })
    );
    await act(async () => {
      second.release([conv("a", { activity: "ready" }), conv("b")]);
    });
    await waitFor(() =>
      expect(result.current.groups[0].conversations.find((c) => c.id === "b")?.activity).toBe(
        "needs_input"
      )
    );
  });
});
