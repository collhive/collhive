/**
 * A browser that still holds the previous employee's push subscription (their session ended
 * without a sign-out) drops it when the next employee's chat loads: the server answers 404 for a
 * device that is not theirs.
 */
import type { CollHiveClient } from "@collhive/api-client";
import type { PushDevice } from "@collhive/chat-core";
import { renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useForgetStaleDevice } from "./useForgetStaleDevice";

const HASH = "d".repeat(64);

function device(over: Partial<PushDevice> = {}): PushDevice {
  return {
    support: () => "supported",
    permission: () => "granted",
    requestPermission: async () => "granted",
    deviceId: vi.fn(async () => HASH),
    subscribe: vi.fn(),
    unsubscribe: vi.fn(async () => {}),
    ...over,
  };
}

const clientWith = (get: () => Promise<unknown>) =>
  ({ getPushSettings: vi.fn(get) }) as unknown as CollHiveClient;

describe("useForgetStaleDevice", () => {
  it("drops a subscription the server does not know for this employee", async () => {
    const push = device();
    const client = clientWith(async () => {
      throw Object.assign(new Error("not found"), { status: 404 });
    });
    renderHook(() => useForgetStaleDevice(client, push));
    await waitFor(() => expect(push.unsubscribe).toHaveBeenCalledOnce());
    expect(client.getPushSettings).toHaveBeenCalledWith(HASH);
  });

  it("keeps the subscription when the server knows it", async () => {
    const push = device();
    const client = clientWith(async () => ({}));
    renderHook(() => useForgetStaleDevice(client, push));
    await waitFor(() => expect(client.getPushSettings).toHaveBeenCalled());
    expect(push.unsubscribe).not.toHaveBeenCalled();
  });

  it("keeps it on any other failure (a network error or a server error)", async () => {
    const push = device();
    const client = clientWith(async () => {
      throw Object.assign(new Error("boom"), { status: 503 });
    });
    renderHook(() => useForgetStaleDevice(client, push));
    await waitFor(() => expect(client.getPushSettings).toHaveBeenCalled());
    expect(push.unsubscribe).not.toHaveBeenCalled();
  });

  it("does nothing without a subscription or on an unsupported browser", async () => {
    const none = device({ deviceId: vi.fn(async () => null) });
    const client = clientWith(async () => ({}));
    renderHook(() => useForgetStaleDevice(client, none));
    await waitFor(() => expect(none.deviceId).toHaveBeenCalled());
    expect(client.getPushSettings).not.toHaveBeenCalled();

    const unsupported = device({ support: () => "unsupported" });
    renderHook(() => useForgetStaleDevice(client, unsupported));
    expect(unsupported.deviceId).not.toHaveBeenCalled();
  });
});
