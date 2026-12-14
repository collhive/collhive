import { describe, expect, it } from "vitest";
import { filenameFromDisposition } from "./http";
import { createClient } from "./index";
import { ApiError } from "./types";

function client(fetchImpl: (url: string, init?: RequestInit) => Promise<Response>) {
  return createClient({
    baseUrl: "https://collhive.test",
    getToken: () => "tok",
    transport: { fetch: fetchImpl as never },
  });
}

describe("downloadAttachment", () => {
  it("requests the owner-only download route with the caller's credentials and returns the bytes", async () => {
    const seen: { url: string; headers: Record<string, string> }[] = [];
    const api = client(async (url, init) => {
      seen.push({ url, headers: init?.headers as Record<string, string> });
      return new Response(new Uint8Array([1, 2, 3]), {
        status: 200,
        headers: {
          "Content-Type": "image/png",
          "Content-Disposition": "inline; filename=\"chart.png\"; filename*=UTF-8''chart.png",
        },
      });
    });

    const file = await api.downloadAttachment("c-1", "a-1");

    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe("https://collhive.test/api/conversations/c-1/attachments/a-1");
    expect(seen[0].headers.Authorization).toBe("Bearer tok");
    expect(new Uint8Array(await file.blob.arrayBuffer())).toEqual(new Uint8Array([1, 2, 3]));
    expect(file.contentType).toBe("image/png");
    expect(file.filename).toBe("chart.png");
    expect(file.inline).toBe(true);
  });

  it("reports an attachment disposition and decodes a non-ASCII name", async () => {
    const api = client(
      async () =>
        new Response("x", {
          status: 200,
          headers: {
            "Content-Type": "application/octet-stream",
            "Content-Disposition":
              "attachment; filename=\"Za___.dxf\"; filename*=UTF-8''Za%C5%BC%C3%B3%C5%82%C4%87.dxf",
          },
        })
    );
    const file = await api.downloadAttachment("c", "a");
    expect(file.inline).toBe(false);
    expect(file.filename).toBe("Zażółć.dxf");
  });

  it("throws the server's refusal as an ApiError (another user's attachment is a 404)", async () => {
    const api = client(
      async () => new Response(JSON.stringify({ detail: "Attachment not found" }), { status: 404 })
    );
    const error = await api.downloadAttachment("c", "a").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 404, message: "API error 404: Attachment not found" });
  });
});

describe("filenameFromDisposition", () => {
  it("prefers filename* and falls back to filename", () => {
    expect(filenameFromDisposition('attachment; filename="a.txt"')).toBe("a.txt");
    expect(filenameFromDisposition("attachment; filename=a.txt")).toBe("a.txt");
    expect(filenameFromDisposition("attachment; filename*=UTF-8''a%20b.txt")).toBe("a b.txt");
    expect(filenameFromDisposition("attachment")).toBeNull();
    expect(filenameFromDisposition("")).toBeNull();
  });
});

describe("uploadAttachment", () => {
  it("posts the file as the raw body with its type and a percent-encoded name", async () => {
    const seen: { url: string; init?: RequestInit }[] = [];
    const api = client(async (url, init) => {
      seen.push({ url, init });
      return new Response(
        JSON.stringify({
          attachment_id: "a-1",
          filename: "Zażółć.dxf",
          media_type: "application/dxf",
          byte_size: 3,
        }),
        { status: 201 }
      );
    });

    const file = new Blob([new Uint8Array([1, 2, 3])]);
    const result = await api.uploadAttachment("c-1", file, {
      mediaType: "application/dxf",
      filename: "Zażółć.dxf",
    });

    expect(result.attachment_id).toBe("a-1");
    expect(seen[0].url).toBe("https://collhive.test/api/conversations/c-1/attachments");
    expect(seen[0].init?.method).toBe("POST");
    expect(seen[0].init?.body).toBe(file);
    const headers = seen[0].init?.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBe("application/dxf");
    expect(headers["X-CollHive-Filename"]).toBe(encodeURIComponent("Zażółć.dxf"));
    expect(headers.Authorization).toBe("Bearer tok");
  });

  it("uses the conversation-less route with the first turn's personas", async () => {
    const urls: string[] = [];
    const api = client(async (url) => {
      urls.push(url);
      return new Response(
        JSON.stringify({ attachment_id: "a", filename: null, media_type: "x/y", byte_size: 1 }),
        { status: 201 }
      );
    });
    await api.uploadAttachment(null, new Blob(["x"]), { personaIds: ["p1", "p2"] });
    expect(urls[0]).toBe("https://collhive.test/api/conversations/attachments?persona_ids=p1%2Cp2");
  });

  it("surfaces a refusal as an ApiError", async () => {
    const api = client(
      async () => new Response(JSON.stringify({ detail: "too big" }), { status: 413 })
    );
    const error = await api.uploadAttachment("c", new Blob(["x"])).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 413 });
  });
});

describe("deleteAttachment", () => {
  it("DELETEs the pending-upload route with the caller's credentials", async () => {
    const seen: { url: string; method?: string; headers: Record<string, string> }[] = [];
    const api = client(async (url, init) => {
      seen.push({ url, method: init?.method, headers: init?.headers as Record<string, string> });
      return new Response(null, { status: 204 });
    });
    await expect(api.deleteAttachment("a-1")).resolves.toBeUndefined();
    expect(seen[0].url).toBe("https://collhive.test/api/conversations/attachments/a-1");
    expect(seen[0].method).toBe("DELETE");
    expect(seen[0].headers.Authorization).toBe("Bearer tok");
  });

  it("surfaces a 404 as an ApiError", async () => {
    const api = client(
      async () => new Response(JSON.stringify({ detail: "nope" }), { status: 404 })
    );
    await expect(api.deleteAttachment("a")).rejects.toMatchObject({ status: 404 });
  });
});

describe("uploadAttachment signal", () => {
  it("passes an AbortSignal through to the request", async () => {
    let signal: AbortSignal | null | undefined;
    const api = client(async (_url, init) => {
      signal = init?.signal;
      return new Response(
        JSON.stringify({ attachment_id: "x", filename: "f", media_type: "a/b", byte_size: 1 }),
        { status: 201 }
      );
    });
    const controller = new AbortController();
    await api.uploadAttachment("c", new Blob(["x"]), { signal: controller.signal });
    expect(signal).toBe(controller.signal);
  });
});

describe("attachmentDownloadRequest", () => {
  it("gives a platform the route's URL and the auth headers to stream it itself", async () => {
    const api = createClient({
      baseUrl: "https://collhive.test/",
      getToken: () => "tok",
      appVersion: "1.2.3",
      transport: { fetch: (async () => new Response()) as never },
    });
    expect(await api.attachmentDownloadRequest("c-1", "a-1")).toEqual({
      url: "https://collhive.test/api/conversations/c-1/attachments/a-1",
      headers: { Authorization: "Bearer tok", "X-CollHive-App-Version": "1.2.3" },
    });
  });

  it("falls back to the CSRF header for a cookie session", async () => {
    const api = createClient({
      baseUrl: "https://collhive.test",
      getToken: () => null,
      getCsrfToken: () => "csrf",
      transport: { fetch: (async () => new Response()) as never },
    });
    expect((await api.attachmentDownloadRequest("c", "a")).headers).toEqual({
      "X-CollHive-Csrf": "csrf",
    });
  });
});

describe("notifyUnauthorized", () => {
  it("runs the client's onUnauthorized hook", () => {
    let called = 0;
    const api = createClient({
      baseUrl: "https://collhive.test",
      getToken: () => "tok",
      onUnauthorized: () => {
        called += 1;
      },
      transport: { fetch: (async () => new Response()) as never },
    });
    api.notifyUnauthorized();
    expect(called).toBe(1);
  });
});
