/**
 * The hook serves the one user it first saw; a user change without
 * a remount neither restores for the new user nor overwrites either entry.
 */
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { getLastConversation, setLastConversation } from "./localUserSettings";
import { useLastConversation } from "./useLastConversation";

const adapter = {} as PlatformAdapter;
const wrapper = ({ children }: { children: ReactNode }) => (
  <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
);

describe("useLastConversation forUser guard", () => {
  beforeEach(() => localStorage.clear());

  it("a different user without a remount: no restore, no overwrite of either entry", async () => {
    setLastConversation("u1", "b");
    setLastConversation("u2", "z");
    const setSelectedId = vi.fn();
    const client = { getConversation: vi.fn().mockResolvedValue({}) };
    const base = {
      client,
      listLoading: false,
      conversations: [{ id: "a" }, { id: "b" }],
      setSelectedId,
    };
    const { rerender } = renderHook((p) => useLastConversation(p), {
      wrapper,
      initialProps: { ...base, userId: "u1", selectedId: null as string | null },
    });
    await waitFor(() => expect(setSelectedId).toHaveBeenCalledWith("b"));
    rerender({ ...base, userId: "u1", selectedId: "b" });
    // Sign-out and in as u2 in the same mount; the open conversation changes.
    setSelectedId.mockClear();
    rerender({ ...base, userId: "u2", selectedId: "b" });
    rerender({ ...base, userId: "u2", selectedId: "a" });
    await new Promise((r) => setTimeout(r, 20));
    expect(setSelectedId).not.toHaveBeenCalled();
    expect(getLastConversation("u1")).toBe("b");
    expect(getLastConversation("u2")).toBe("z");
  });
});
