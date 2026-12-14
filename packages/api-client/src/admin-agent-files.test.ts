/**
 * The Admin Assistant's files: upload, download and discard on the right
 * routes, and the `file_ids` / `file` frame of the agent socket.
 *
 * External seams mocked: fetch and WebSocket. Everything else is real: makeHttp, createClient,
 * the multipart body, the Content-Disposition parsing and the frame routing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectAdminAgent } from "./agent-ws";
import { createClient } from "./index";

const FILES = "http://localhost:8000/api/admin/agent/files";

function setup(response: () => Response) {
  const fetchMock = vi.fn(async () => response());
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
  const call = (i = 0) => {
    const [url, init] = fetchMock.mock.calls[i] as unknown as [string, RequestInit];
    return { url, method: (init.method as string).toUpperCase(), init };
  };
  return { client, call };
}

const FILE = {
  id: "f1",
  number: 1,
  token: "<attachment:1>",
  direction: "upload",
  name: "smb.zip",
  content_type: "application/zip",
  size: 3,
  expired: false,
};

describe("admin agent file wrappers", () => {
  it("uploads the file as multipart to the files route", async () => {
    const { client, call } = setup(
      () =>
        new Response(JSON.stringify(FILE), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        })
    );
    const out = await client.admin.uploadAdminAgentFile(
      new File(["zip"], "smb.zip", { type: "application/zip" })
    );
    expect(out).toEqual(FILE);
    const sent = call();
    expect(sent).toMatchObject({ url: FILES, method: "POST" });
    const form = sent.init.body as FormData;
    expect((form.get("file") as File).name).toBe("smb.zip");
  });

  it("downloads a file as a blob with the name the server gave it", async () => {
    const { client, call } = setup(
      () =>
        new Response("PK", {
          status: 200,
          headers: {
            "Content-Disposition": "attachment; filename*=UTF-8''my%20export.zip",
          },
        })
    );
    const out = await client.admin.downloadAdminAgentFile("f1");
    expect(call()).toMatchObject({ url: `${FILES}/f1`, method: "GET" });
    expect(out.filename).toBe("my export.zip");
    expect(await out.blob.text()).toBe("PK");
  });

  it("discards a not-yet-sent attachment", async () => {
    const { client, call } = setup(() => new Response(null, { status: 204 }));
    await client.admin.discardAdminAgentFile("f1");
    expect(call()).toMatchObject({ url: `${FILES}/f1`, method: "DELETE" });
  });
});

class StubWebSocket {
  readyState = 1;
  onopen: (() => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  onclose: ((e: CloseEvent) => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  sentMessages: string[] = [];
  send(data: string) {
    this.sentMessages.push(data);
  }
  close() {}
}

describe("connectAdminAgent — files", () => {
  let originalWS: typeof WebSocket;
  let stub: StubWebSocket;
  beforeEach(() => {
    originalWS = globalThis.WebSocket;
    // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
    (globalThis as any).WebSocket = class extends StubWebSocket {
      constructor() {
        super();
        stub = this;
      }
    };
    (globalThis.WebSocket as unknown as { OPEN: number }).OPEN = 1;
  });
  afterEach(() => {
    globalThis.WebSocket = originalWS;
  });

  it("sends the attached file ids with the prompt, only when there are some", () => {
    const conn = connectAdminAgent({ baseUrl: "http://localhost:8000", getToken: () => "t" }, {});
    conn.sendPrompt("hi", { fileIds: ["f1", "f2"] });
    conn.sendPrompt("plain");
    expect(JSON.parse(stub.sentMessages[0])).toMatchObject({
      prompt: "hi",
      file_ids: ["f1", "f2"],
    });
    expect(JSON.parse(stub.sentMessages[1])).not.toHaveProperty("file_ids");
  });

  it("routes a file frame to onFile", () => {
    const onFile = vi.fn();
    connectAdminAgent({ baseUrl: "http://localhost:8000", getToken: () => "t" }, { onFile });
    stub.onmessage?.({
      data: JSON.stringify({
        type: "file",
        id: "f9",
        token: "<attachment:3>",
        name: "x.zip",
        content_type: "application/zip",
        size: 10,
        direction: "download",
      }),
    } as MessageEvent);
    expect(onFile).toHaveBeenCalledWith({
      id: "f9",
      token: "<attachment:3>",
      name: "x.zip",
      content_type: "application/zip",
      size: 10,
      direction: "download",
    });
  });
});
