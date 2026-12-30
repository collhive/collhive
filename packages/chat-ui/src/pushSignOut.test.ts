/**
 * Signing out turns this device's notifications off first: the server forgets the subscription and
 * the browser drops it. Best effort and bounded: a failing or hanging server never keeps the
 * employee signed in.
 */
import type { CollHiveClient } from "@collhive/api-client";
import type { PushDevice } from "@collhive/chat-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetThisDevice, signOutForgettingDevice } from "./pushSignOut";

const HASH = "e".repeat(64);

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

const clientWith = (del: (hash: string) => Promise<void>) =>
  ({ deletePushSubscription: vi.fn(del) }) as unknown as CollHiveClient;

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("forgetThisDevice", () => {
  it("deletes the device on the server, then drops the browser's subscription", async () => {
    const push = device();
    const client = clientWith(async () => {});
    await forgetThisDevice(client, push);
    expect(client.deletePushSubscription).toHaveBeenCalledWith(HASH);
    expect(push.unsubscribe).toHaveBeenCalledOnce();
  });

  it("does nothing on a device with no subscription", async () => {
    const push = device({ deviceId: vi.fn(async () => null) });
    const client = clientWith(async () => {});
    await forgetThisDevice(client, push);
    expect(client.deletePushSubscription).not.toHaveBeenCalled();
    expect(push.unsubscribe).not.toHaveBeenCalled();
  });

  it("does nothing where there is no push device or it is unsupported", async () => {
    const client = clientWith(async () => {});
    await forgetThisDevice(client, undefined);
    await forgetThisDevice(client, device({ support: () => "unsupported" }));
    expect(client.deletePushSubscription).not.toHaveBeenCalled();
  });

  it("still drops the browser's subscription when the server call fails, and does not throw", async () => {
    const push = device();
    const client = clientWith(async () => {
      throw new Error("500");
    });
    await expect(forgetThisDevice(client, push)).resolves.toBeUndefined();
    expect(push.unsubscribe).toHaveBeenCalledOnce();
  });

  it("gives up on a server that never answers, so sign-out goes on", async () => {
    const push = device();
    const client = clientWith(() => new Promise(() => {}));
    const done = forgetThisDevice(client, push);
    await vi.advanceTimersByTimeAsync(3100);
    await expect(done).resolves.toBeUndefined();
  });
});

describe("signOutForgettingDevice", () => {
  it("deletes the device while the session still exists, and only then ends the session", async () => {
    const events: string[] = [];
    let sessionActive = true;
    const push = device({
      unsubscribe: vi.fn(async () => {
        events.push("unsubscribe");
      }),
    });
    const client = clientWith(async () => {
      // The call needs the session: it would be refused once the session is cleared.
      events.push(sessionActive ? "delete(session ok)" : "delete(NO SESSION)");
    });
    await signOutForgettingDevice(client, push, () => {
      events.push("signOut");
      sessionActive = false;
    });
    expect(events).toEqual(["delete(session ok)", "unsubscribe", "signOut"]);
  });

  it("still signs out when the server cannot be told", async () => {
    const signOut = vi.fn();
    const client = clientWith(async () => {
      throw new Error("offline");
    });
    await signOutForgettingDevice(client, device(), signOut).catch(() => {});
    expect(signOut).toHaveBeenCalledOnce();
  });
});
