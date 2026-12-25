/**
 * Sociable test for Try it's live view: a tool that streams first mints its call id and
 * handle (`POST …/try/live`), the run carries that id as `live_call_id`, the live view opens
 * with the handle in the body while the run is going, shows the first frame and line, and once
 * the run answers the view is gone and the kept last frame is among Try it's files.
 *
 * Cluster: ServiceEditPageInner -> ServiceTryTab / ToolLiveView (chat-ui) / TryResult ->
 * useClient (real) -> fetch (seam). Mocked: fetch, next/navigation.
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { openTryLiveView } from "../_components/ServiceTryTab";
import {
  BASE,
  calls,
  installReplaceState,
  loadedPageBudget,
  nav,
  revision,
  routeFetch,
  service,
  tool,
} from "../testSupport";
import { ServiceEditPageInner } from "./ServiceEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", async () => {
  const support = await import("../testSupport");
  return support.navigationMock("/admin/tools/services/svc-1");
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const SVC = `${BASE}/svc-1`;
const enc = new TextEncoder();
const JPEG = Uint8Array.from([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3, 0xff, 0xd9]);

function part(type: string, data: Uint8Array): Uint8Array {
  const head = enc.encode(
    `--collhive-stream\r\nContent-Type: ${type}\r\nContent-Length: ${data.length}\r\n\r\n`
  );
  const out = new Uint8Array(head.length + data.length + 2);
  out.set(head, 0);
  out.set(data, head.length);
  out.set(enc.encode("\r\n"), head.length + data.length);
  return out;
}

const STREAMING = tool({ name: "browse", streams: true, description: "Browse a page." });
const PLAIN = tool({ name: "greet", streams: false });

let restoreAsyncBudget = () => {};
beforeAll(() => {
  installReplaceState();
  restoreAsyncBudget = loadedPageBudget();
});
afterAll(() => restoreAsyncBudget());
beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  nav.set("tab=try");
  return render(
    <AuthProvider>
      <ServiceEditPageInner serviceId="svc-1" />
    </AuthProvider>
  );
}

function tryResponse(files: unknown[] = []) {
  return {
    outcome: "ok",
    ok: true,
    result: { done: true },
    error: null,
    logs: [],
    logs_dropped: 0,
    crash: null,
    stderr_tail: null,
    files,
    duration_ms: 12,
    revision_id: "rev-2",
    revision_number: 2,
    source_hash: "h",
    needs_credential: null,
    needs_oauth: false,
  };
}

describe("Try it: a tool with a live view", () => {
  it("mints, runs with the call id, shows the view while it runs and the kept frame after", async () => {
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        controller = c;
      },
    });
    let finishRun!: (r: Response) => void;
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [STREAMING] }),
      [`GET ${SVC}/revisions`]: () => [revision({ id: "rev-2", number: 2 })],
      [`POST ${SVC}/try/live`]: () => ({
        call_id: "call-9",
        handle: "mint.handle",
        expires_in_seconds: 400,
      }),
      "POST /api/live-view/stream": () => new Response(stream, { status: 200 }),
    });
    const routed = fetchStub.getMockImplementation() as (...a: unknown[]) => Promise<Response>;
    fetchStub.mockImplementation((url: string, init?: RequestInit) =>
      url.endsWith(`${SVC}/try`) && init?.method === "POST"
        ? new Promise<Response>((resolve) => {
            finishRun = resolve;
          })
        : routed(url, init)
    );
    let n = 0;
    vi.spyOn(URL, "createObjectURL").mockImplementation(() => `blob:live-${++n}`);
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));

    // The id and handle are minted first; the run carries the id.
    await waitFor(() => expect(finishRun).toBeDefined());
    expect(calls(fetchStub, "POST", `${SVC}/try/live`)).toHaveLength(1);
    const run = fetchStub.mock.calls.find(
      ([u, i]) => String(u).endsWith(`${SVC}/try`) && (i as RequestInit).method === "POST"
    );
    expect(JSON.parse((run?.[1] as RequestInit).body as string)).toMatchObject({
      tool: "browse",
      live_call_id: "call-9",
    });

    // The view opens with the handle in the body, never the URL, and shows nothing yet.
    await waitFor(() =>
      expect(calls(fetchStub, "POST", "/api/live-view/stream")).toEqual([
        { method: "POST", path: "/api/live-view/stream", body: { handle: "mint.handle" } },
      ])
    );
    expect(screen.queryByRole("img", { name: "Live view of browse" })).toBeNull();

    await act(async () => {
      controller.enqueue(part("image/jpeg", JPEG));
      controller.enqueue(part("text/plain; charset=utf-8", enc.encode("Loading the page")));
    });
    expect(await screen.findByRole("img", { name: "Live view of browse" })).toBeInTheDocument();
    expect(await screen.findByText("Loading the page")).toBeInTheDocument();

    // The run answers: the view goes, the kept frame is among the files.
    await act(async () => {
      finishRun(
        new Response(
          JSON.stringify(
            tryResponse([
              {
                name: "live-view-browse.jpg",
                size: 9,
                content_type: "image/jpeg",
                data_base64: btoa(String.fromCharCode(...JPEG)),
              },
            ])
          ),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    });
    const block = await screen.findByTestId("try-files-sent");
    expect(block).toHaveTextContent("live-view-browse.jpg");
    expect(screen.queryByRole("img", { name: "Live view of browse" })).toBeNull();
  });

  it("a tool that does not stream mints nothing and runs as before", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [PLAIN] }),
      [`GET ${SVC}/revisions`]: () => [revision({ id: "rev-2", number: 2 })],
      [`POST ${SVC}/try`]: () => tryResponse(),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    await screen.findByTestId("try-output");
    expect(calls(fetchStub, "POST", `${SVC}/try/live`)).toEqual([]);
    const [run] = calls(fetchStub, "POST", `${SVC}/try`).filter((c) => c.path === `${SVC}/try`);
    expect(run.body).not.toHaveProperty("live_call_id");
  });

  it("a failed mint just runs without a live view", async () => {
    routeFetch(fetchStub, {
      [`GET ${SVC}`]: () => service({ tools: [STREAMING] }),
      [`GET ${SVC}/revisions`]: () => [revision({ id: "rev-2", number: 2 })],
      [`POST ${SVC}/try/live`]: () => new Response("{}", { status: 500 }),
      [`POST ${SVC}/try`]: () => tryResponse(),
    });
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Run" }));
    await screen.findByTestId("try-output");
    const [run] = calls(fetchStub, "POST", `${SVC}/try`).filter((c) => c.path === `${SVC}/try`);
    expect(run.body).not.toHaveProperty("live_call_id");
  });
});

describe("openTryLiveView", () => {
  const notYet = Object.assign(new Error("gone"), { status: 404 });

  it("retries a 404 while the run's container starts, then returns the stream", async () => {
    const ok = new Response("x");
    const open = vi
      .fn()
      .mockRejectedValueOnce(notYet)
      .mockRejectedValueOnce(notYet)
      .mockResolvedValueOnce(ok);
    const wait = vi.fn().mockResolvedValue(undefined);
    const got = await openTryLiveView(open, wait)("h", new AbortController().signal);
    expect(got).toBe(ok);
    expect(open).toHaveBeenCalledTimes(3);
    expect(wait).toHaveBeenCalledTimes(2);
  });

  it("gives up at once on anything but a 404, and when aborted", async () => {
    const busy = Object.assign(new Error("full"), { status: 429 });
    const open = vi.fn().mockRejectedValue(busy);
    await expect(openTryLiveView(open, vi.fn())("h", new AbortController().signal)).rejects.toBe(
      busy
    );
    expect(open).toHaveBeenCalledTimes(1);

    const controller = new AbortController();
    controller.abort();
    const again = vi.fn().mockRejectedValue(notYet);
    await expect(openTryLiveView(again, vi.fn())("h", controller.signal)).rejects.toBe(notYet);
    expect(again).toHaveBeenCalledTimes(1);
  });
});
