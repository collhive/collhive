/**
 * Phone and desktop notifications: each call goes to its own route with the device addressed by
 * the hash of its endpoint, and a refusal reaches the caller as an ApiError.
 *
 * External seam mocked: fetch. Everything else is real.
 */
import { describe, expect, it, vi } from "vitest";
import { ApiError, createClient } from "./index";

const HASH = "a".repeat(64);
const SETTINGS = {
  endpoint_hash: HASH,
  notify_answers: true,
  notify_waiting: false,
  notify_automations: true,
  label: "Chrome on Android",
};

function setup(response: () => Response) {
  const fetchMock = vi.fn(async () => response());
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
  const call = () => {
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    return {
      url,
      method: String(init.method).toUpperCase(),
      body: init.body ? JSON.parse(String(init.body)) : undefined,
    };
  };
  return { client, call };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("push", () => {
  it("reads the config", async () => {
    const { client, call } = setup(() => json({ enabled: true, public_key: "BKey" }));
    expect(await client.getPushConfig()).toEqual({ enabled: true, public_key: "BKey" });
    expect(call()).toMatchObject({ url: "http://localhost:8000/api/push/config", method: "GET" });
  });

  it("subscribes with the flattened subscription", async () => {
    const { client, call } = setup(() => json(SETTINGS));
    const body = { endpoint: "https://push.example/x", p256dh: "p", auth: "a", label: "Chrome" };
    expect(await client.subscribePush(body)).toEqual(SETTINGS);
    expect(call()).toMatchObject({ method: "POST", body });
    expect(call().url).toBe("http://localhost:8000/api/push/subscriptions");
  });

  it("reads, changes and removes a device by its hash", async () => {
    const read = setup(() => json(SETTINGS));
    await read.client.getPushSettings(HASH);
    expect(read.call()).toMatchObject({ method: "GET" });
    expect(read.call().url).toBe(`http://localhost:8000/api/push/subscriptions/${HASH}`);

    const patch = setup(() => json(SETTINGS));
    await patch.client.updatePushSettings(HASH, { notify_waiting: false });
    expect(patch.call()).toMatchObject({ method: "PATCH", body: { notify_waiting: false } });

    const del = setup(() => new Response(null, { status: 204 }));
    await del.client.deletePushSubscription(HASH);
    expect(del.call()).toMatchObject({ method: "DELETE" });
  });

  it("surfaces a refusal as an ApiError", async () => {
    const { client } = setup(() => json({ detail: "This device has no notifications." }, 404));
    await expect(client.getPushSettings(HASH)).rejects.toBeInstanceOf(ApiError);
  });
});
