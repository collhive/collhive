import { describe, expect, it } from "vitest";
import { createClient } from "./index";
import { ApiError } from "./types";

function client(fetchImpl: (url: string, init?: RequestInit) => Promise<Response>) {
  return createClient({
    baseUrl: "https://collhive.test",
    getToken: () => "tok",
    transport: { fetch: fetchImpl as never },
  });
}

describe("openLiveView", () => {
  it("posts the handle in the body, never the URL, with the caller's credentials", async () => {
    const seen: { url: string; init?: RequestInit }[] = [];
    const api = client(async (url, init) => {
      seen.push({ url, init });
      return new Response("x", {
        status: 200,
        headers: { "Content-Type": "multipart/x-mixed-replace; boundary=collhive-stream" },
      });
    });
    const controller = new AbortController();
    const res = await api.openLiveView("the.handle", controller.signal);
    expect(res.headers.get("Content-Type")).toContain("multipart/x-mixed-replace");
    expect(seen[0].url).toBe("https://collhive.test/api/live-view/stream");
    expect(seen[0].url).not.toContain("the.handle");
    expect(seen[0].init?.method).toBe("POST");
    expect(JSON.parse(String(seen[0].init?.body))).toEqual({ handle: "the.handle" });
    expect((seen[0].init?.headers as Record<string, string>).Authorization).toBe("Bearer tok");
    expect(seen[0].init?.signal).toBe(controller.signal);
  });

  it.each([404, 429])("throws an ApiError for a %s", async (status) => {
    const api = client(async () => new Response(JSON.stringify({ detail: "no" }), { status }));
    const error = await api.openLiveView("h").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(status);
  });
});

describe("tryServiceLive", () => {
  it("mints the call id and handle for a service", async () => {
    const seen: { url: string; method?: string }[] = [];
    const api = client(async (url, init) => {
      seen.push({ url, method: init?.method });
      return new Response(JSON.stringify({ call_id: "c1", handle: "h", expires_in_seconds: 400 }), {
        status: 200,
      });
    });
    const live = await api.admin.tryServiceLive("s1");
    expect(live).toEqual({ call_id: "c1", handle: "h", expires_in_seconds: 400 });
    expect(seen[0]).toEqual({
      url: "https://collhive.test/api/admin/tools/services/s1/try/live",
      method: "POST",
    });
  });
});
