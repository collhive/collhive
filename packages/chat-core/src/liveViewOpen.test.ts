import { describe, expect, it, vi } from "vitest";
import {
  abortableSleep,
  handleExpiresAt,
  LIVE_VIEW_BUSY_RETRIES,
  openLiveViewRetrying,
} from "./liveViewOpen";

const err = (status: number) => Object.assign(new Error(`status ${status}`), { status });
function handleExpiring(atSeconds: number): string {
  const payload = btoa(JSON.stringify({ v: 1, e: atSeconds }))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
  return `${payload}.sig`;
}
const instantSleep = () => Promise.resolve();

describe("handleExpiresAt", () => {
  it("reads the expiry from the payload and is null for anything else", () => {
    expect(handleExpiresAt(handleExpiring(1_700_000_000))).toBe(1_700_000_000_000);
    expect(handleExpiresAt("garbage")).toBeNull();
    expect(handleExpiresAt("")).toBeNull();
  });
});

describe("openLiveViewRetrying", () => {
  const signal = () => new AbortController().signal;

  it("retries a 404 (the stream is not registered yet) until the stream is there", async () => {
    const ok = new Response("x");
    const open = vi
      .fn()
      .mockRejectedValueOnce(err(404))
      .mockRejectedValueOnce(err(404))
      .mockResolvedValue(ok);
    const sleep = vi.fn().mockResolvedValue(undefined);
    const got = await openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
      now: () => 1_000_000_000_000,
      sleep,
    });
    expect(got).toBe(ok);
    expect(open).toHaveBeenCalledTimes(3);
    expect(sleep).toHaveBeenCalledTimes(2);
    expect(sleep.mock.calls[0][0]).toBe(1000);
  });

  it("stops retrying a 404 once the handle has expired", async () => {
    const open = vi.fn().mockRejectedValue(err(404));
    let t = 1_000_000;
    const rejected = openLiveViewRetrying(open, handleExpiring(1_000 + 3), signal(), {
      now: () => t,
      sleep: async (ms) => {
        t += ms;
      },
    });
    await expect(rejected).rejects.toMatchObject({ status: 404 });
    expect(open.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(open.mock.calls.length).toBeLessThanOrEqual(4);
  });

  it("stops at once on a 410: the call is over", async () => {
    const open = vi.fn().mockRejectedValue(err(410));
    const sleep = vi.fn();
    await expect(
      openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
        now: () => 1_000_000_000_000,
        sleep,
      })
    ).rejects.toMatchObject({ status: 410 });
    expect(open).toHaveBeenCalledTimes(1);
    expect(sleep).not.toHaveBeenCalled();
  });

  it("gives up after its bound even though the handle is good for much longer", async () => {
    const open = vi.fn().mockRejectedValue(err(404));
    let t = 1_000_000_000_000;
    const slept: number[] = [];
    await expect(
      openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
        boundMs: 5000,
        now: () => t,
        sleep: async (ms) => {
          slept.push(ms);
          t += ms;
        },
      })
    ).rejects.toMatchObject({ status: 404 });
    // About once a second for the 5 s, not for the handle's remaining lifetime.
    expect(open.mock.calls.length).toBeGreaterThanOrEqual(4);
    expect(open.mock.calls.length).toBeLessThanOrEqual(6);
    expect(slept.reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(5000);
  });

  it("the chat's default bound is short (30 s), a longer one can be passed (Try it)", async () => {
    const attempts = async (boundMs?: number) => {
      const open = vi.fn().mockRejectedValue(err(404));
      let t = 1_000_000_000_000;
      await openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
        ...(boundMs ? { boundMs } : {}),
        now: () => t,
        sleep: async (ms) => {
          t += ms;
        },
      }).catch(() => {});
      return open.mock.calls.length;
    };
    const chat = await attempts();
    const tryIt = await attempts(120_000);
    expect(chat).toBeGreaterThanOrEqual(28);
    expect(chat).toBeLessThanOrEqual(32);
    expect(tryIt).toBeGreaterThan(100);
  });

  it("retries a 429 only a couple of times, with a growing wait", async () => {
    const open = vi.fn().mockRejectedValue(err(429));
    const waits: number[] = [];
    await expect(
      openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
        now: () => 1_000_000_000_000,
        sleep: async (ms) => {
          waits.push(ms);
        },
      })
    ).rejects.toMatchObject({ status: 429 });
    expect(open).toHaveBeenCalledTimes(LIVE_VIEW_BUSY_RETRIES + 1);
    expect(waits).toEqual([2000, 4000]);
  });

  it.each([401, 403, 500, undefined])("does not retry %s", async (status) => {
    const open = vi.fn().mockRejectedValue(status ? err(status) : new Error("network"));
    await expect(
      openLiveViewRetrying(open, handleExpiring(2_000_000_000), signal(), {
        now: () => 1_000_000_000_000,
        sleep: instantSleep,
      })
    ).rejects.toBeTruthy();
    expect(open).toHaveBeenCalledTimes(1);
  });

  it("an abort during the wait ends the retrying at once", async () => {
    const controller = new AbortController();
    const open = vi.fn().mockRejectedValue(err(404));
    const pending = openLiveViewRetrying(open, handleExpiring(2_000_000_000), controller.signal, {
      now: () => 1_000_000_000_000,
    });
    await new Promise((r) => setTimeout(r, 20));
    controller.abort();
    await expect(pending).rejects.toMatchObject({ status: 404 });
    expect(open).toHaveBeenCalledTimes(1);
  });
});

describe("abortableSleep", () => {
  it("resolves early on abort and at once for an aborted signal", async () => {
    const controller = new AbortController();
    const started = Date.now();
    const slept = abortableSleep(5000, controller.signal);
    controller.abort();
    await slept;
    expect(Date.now() - started).toBeLessThan(1000);
    await abortableSleep(5000, controller.signal);
  });
});
