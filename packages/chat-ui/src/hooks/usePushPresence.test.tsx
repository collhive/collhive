/** The page's report: sent at once, again every minute while visible, and not while hidden. */
import { PUSH_PRESENCE_HEARTBEAT_MS, type PushDevice } from "@collhive/chat-core";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { usePushPresence } from "./usePushPresence";

const HASH = "c".repeat(64);
const push: PushDevice = {
  support: () => "supported",
  permission: () => "granted",
  requestPermission: async () => "granted",
  deviceId: async () => HASH,
  subscribe: vi.fn(),
  unsubscribe: vi.fn(),
};

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { value: state, configurable: true });
}

beforeEach(() => {
  vi.useFakeTimers();
  setVisibility("visible");
});
afterEach(() => {
  vi.useRealTimers();
  setVisibility("visible");
});

function mount(send = vi.fn()) {
  const view = renderHook(() =>
    usePushPresence({
      push,
      enabled: true,
      socketOpen: true,
      conversationId: "conv-1",
      onScreen: true,
      send,
      version: 0,
    })
  );
  return { send, ...view };
}

describe("usePushPresence", () => {
  it("reports at once, then again on every heartbeat while visible", async () => {
    const { send } = mount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenLastCalledWith(HASH, "conv-1", true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PUSH_PRESENCE_HEARTBEAT_MS);
    });
    expect(send).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PUSH_PRESENCE_HEARTBEAT_MS);
    });
    expect(send).toHaveBeenCalledTimes(3);
  });

  it("sends no heartbeat while the page is hidden, and says so once when it hides", async () => {
    const { send } = mount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    setVisibility("hidden");
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(send).toHaveBeenLastCalledWith(HASH, "conv-1", false);
    const calls = send.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PUSH_PRESENCE_HEARTBEAT_MS * 3);
    });
    expect(send.mock.calls.length).toBe(calls);
  });

  it("stops the heartbeat when the page unmounts", async () => {
    const { send, unmount } = mount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    unmount();
    const calls = send.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PUSH_PRESENCE_HEARTBEAT_MS * 2);
    });
    expect(send.mock.calls.length).toBe(calls);
  });
});
