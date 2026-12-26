/**
 * The live view of a running tool call, against a mocked relay stream: nothing until the first
 * part, a frame then a line, only the latest object URL held, abort on unmount and on the end,
 * a 404 / 429 shows nothing, the enlarge action and the accessibility attributes.
 */
import type { ToolLive, Turn } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";
import ToolLiveView from "./ToolLiveView";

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
const frame = () => part("image/jpeg", JPEG);
const line = (t: string) => part("text/plain; charset=utf-8", enc.encode(t));
const END = enc.encode("--collhive-stream--\r\n");

/** A relay body the test pushes parts into. */
function relay() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  return {
    response: new Response(body, { status: 200 }),
    push: (bytes: Uint8Array) => controller.enqueue(bytes),
    close: () => controller.close(),
  };
}

/** Fake timers: the announce throttle, the retry sleep and the end hold are driven explicitly. */
const tick = (ms = 0) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
const settle = async () => {
  for (let i = 0; i < 6; i++) await tick(0);
};

const live: ToolLive = {
  callId: "call-1",
  tool: "browse",
  serverId: "svc",
  serverKind: "service",
  maxFps: 10,
  kinds: ["frame", "text"],
  handle: "the.handle",
};

let created: string[];
let revoked: string[];

beforeEach(() => {
  created = [];
  revoked = [];
  let n = 0;
  vi.spyOn(URL, "createObjectURL").mockImplementation(() => {
    const url = `blob:frame-${++n}`;
    created.push(url);
    return url;
  });
  vi.spyOn(URL, "revokeObjectURL").mockImplementation((url) => {
    revoked.push(url);
  });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("ToolLiveView", () => {
  it("shows nothing until the first part arrives, then the picture and the line", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    render(<ToolLiveView live={live} open={open} />);
    expect(open).toHaveBeenCalledWith("the.handle", expect.any(AbortSignal));
    expect(screen.queryByText("Live view")).toBeNull();
    expect(screen.queryByRole("img")).toBeNull();
    await act(async () => {
      r.push(frame());
    });
    const img = await screen.findByRole("img", { name: "Live view of browse" });
    expect(img.getAttribute("src")).toBe("blob:frame-1");
    expect(screen.getByText("Live view")).toBeTruthy();
    await act(async () => {
      r.push(line("Opening the page"));
    });
    expect((await screen.findByTestId("tool-live-line")).textContent).toBe("Opening the page");
  });

  it("a line alone is enough to show the view", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    await act(async () => {
      r.push(line("Warming up"));
    });
    expect((await screen.findByTestId("tool-live-line")).textContent).toBe("Warming up");
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("keeps only the latest picture: each new one revokes the one before", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    for (let i = 0; i < 3; i++) {
      await act(async () => {
        r.push(frame());
      });
      await waitFor(() => expect(created).toHaveLength(i + 1));
    }
    expect(screen.getByRole("img").getAttribute("src")).toBe("blob:frame-3");
    expect(revoked).toEqual(["blob:frame-1", "blob:frame-2"]);
  });

  it("aborts the request and revokes the picture on unmount", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    const { unmount } = render(<ToolLiveView live={live} open={open} />);
    await act(async () => {
      r.push(frame());
    });
    await screen.findByRole("img");
    const signal = open.mock.calls[0][1] as AbortSignal;
    expect(signal.aborted).toBe(false);
    unmount();
    expect(signal.aborted).toBe(true);
    expect(revoked).toContain("blob:frame-1");
  });

  it("disappears when the stream ends, and when the closing delimiter arrives", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    await act(async () => {
      r.push(frame());
    });
    await screen.findByRole("img");
    await act(async () => {
      r.push(END);
    });
    await waitFor(() => expect(screen.queryByRole("img")).toBeNull());
    expect(screen.queryByText("Live view")).toBeNull();
  });

  it.each([404, 429])("shows nothing, and no error, for a %s", async (status) => {
    const open = vi.fn().mockRejectedValue(Object.assign(new Error("no"), { status }));
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    render(<ToolLiveView live={live} open={open} />);
    await waitFor(() => expect(open).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByText("Live view")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(error).not.toHaveBeenCalled();
  });

  it("a malformed body ends the view quietly", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    await act(async () => {
      r.push(frame());
    });
    await screen.findByRole("img");
    await act(async () => {
      r.push(enc.encode("<html>garbage that is long enough to be read</html>"));
    });
    await waitFor(() => expect(screen.queryByRole("img")).toBeNull());
  });

  it("the picture enlarges and shrinks from a button the keyboard reaches", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    await act(async () => {
      r.push(frame());
    });
    const button = await screen.findByRole("button", { name: "Enlarge the live view of browse" });
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(button.tabIndex).toBe(0);
    fireEvent.click(button);
    const smaller = screen.getByRole("button", { name: "Make smaller the live view of browse" });
    expect(smaller.getAttribute("aria-expanded")).toBe("true");
    expect((screen.getByRole("img") as HTMLImageElement).style.maxWidth).toBe("100%");
  });

  it("the status line is in a polite live region that exists before it has text", async () => {
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    const region = screen.getByTestId("tool-live-text");
    expect(region.getAttribute("aria-live")).toBe("polite");
    expect(region.textContent).toBe("");
    await act(async () => {
      r.push(line("Step 2 of 5"));
    });
    await waitFor(() => expect(region.textContent).toBe("Step 2 of 5"));
    expect(screen.getByTestId("tool-live-text")).toBe(region);
  });
});

describe("ToolLiveView: opening, ending and announcing", () => {
  const notThere = Object.assign(new Error("not registered yet"), { status: 404 });

  it("a first 404 (the runner has not registered the stream yet) is retried and the view then appears", async () => {
    const r = relay();
    const open = vi.fn().mockRejectedValueOnce(notThere).mockResolvedValue(r.response);
    vi.useFakeTimers();
    render(<ToolLiveView live={live} open={open} />);
    await settle();
    expect(open).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("img")).toBeNull();
    await tick(3000);
    await settle();
    expect(open).toHaveBeenCalledTimes(2);
    await act(async () => {
      r.push(frame());
    });
    await settle();
    expect(screen.getByRole("img", { name: "Live view of browse" })).toBeTruthy();
  });

  it("a 410 (the call is over) ends it at once: no retry, nothing shown", async () => {
    const open = vi.fn().mockRejectedValue(Object.assign(new Error("over"), { status: 410 }));
    const onEnded = vi.fn();
    render(<ToolLiveView live={live} open={open} onEnded={onEnded} />);
    await waitFor(() => expect(onEnded).toHaveBeenCalledWith("call-1"));
    expect(open).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("tool-live-line")).toBeNull();
  });

  it("reports the end of the stream so the turn can drop the entry, and lets go of the request", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    const onEnded = vi.fn();
    render(<ToolLiveView live={live} open={open} onEnded={onEnded} />);
    await act(async () => {
      r.push(frame());
      r.push(END);
    });
    await waitFor(() => expect(onEnded).toHaveBeenCalledWith("call-1"));
    expect((open.mock.calls[0][1] as AbortSignal).aborted).toBe(true);
  });

  it("announces the final line when the stream ends, even if the throttle was holding it", async () => {
    vi.useFakeTimers();
    const r = relay();
    const onEnded = vi.fn();
    render(
      <ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} onEnded={onEnded} />
    );
    const region = screen.getByTestId("tool-live-text");
    await act(async () => {
      r.push(line("first"));
    });
    await settle();
    expect(region.textContent).toBe("first");
    await act(async () => {
      r.push(line("the last one"));
      r.push(END);
    });
    await settle();
    // No time has passed: the end flushes the line the throttle was holding, and the region is
    // kept for a moment.
    expect(region.textContent).toBe("the last one");
    expect(onEnded).not.toHaveBeenCalled();
    await tick(1499);
    expect(onEnded).not.toHaveBeenCalled();
    await tick(1);
    expect(onEnded).toHaveBeenCalledWith("call-1");
  });

  it("aborts the request at once when a part is malformed", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    render(<ToolLiveView live={live} open={open} />);
    await act(async () => {
      r.push(enc.encode("<html>garbage that is long enough to be read as a part</html>"));
    });
    await waitFor(() => expect((open.mock.calls[0][1] as AbortSignal).aborted).toBe(true));
  });

  it("shows every line but announces at most about one a second", async () => {
    vi.useFakeTimers();
    const r = relay();
    render(<ToolLiveView live={live} open={vi.fn().mockResolvedValue(r.response)} />);
    const region = screen.getByTestId("tool-live-text");
    await act(async () => {
      r.push(line("one"));
    });
    await settle();
    expect(region.textContent).toBe("one");
    await act(async () => {
      r.push(line("two"));
      r.push(line("three"));
    });
    await settle();
    // Shown at once ...
    expect(screen.getByTestId("tool-live-line").textContent).toBe("three");
    // ... but the region has not been told yet, and then hears only the newest.
    expect(region.textContent).toBe("one");
    await tick(999);
    expect(region.textContent).toBe("one");
    await tick(1);
    expect(region.textContent).toBe("three");
  });
});

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "go",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

describe("ToolLiveView in the message bubble: the end of a call", () => {
  function bubble(
    t: Turn,
    open: (h: string, s: AbortSignal) => Promise<Response>,
    onEnd = vi.fn()
  ) {
    return (
      <MessageBubble
        turn={t}
        detailedView={false}
        appDisplayName="Acme"
        popupCount={0}
        onInlineConnect={vi.fn()}
        openLiveView={open}
        onLiveViewEnded={onEnd}
      />
    );
  }

  it("announces the final line when the turn marks the view ending right after the last part", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    const onEnd = vi.fn();
    vi.useFakeTimers();
    const { rerender } = render(bubble(turn({ liveViews: [live] }), open, onEnd));
    await act(async () => {
      r.push(line("working"));
    });
    await settle();
    const region = screen.getByTestId("tool-live-text");
    expect(region.textContent).toBe("working");
    // The last line, then (a tool returned) the engine marks the view ending, then the stream ends.
    await act(async () => {
      r.push(line("all done"));
    });
    rerender(bubble(turn({ liveViews: [{ ...live, ending: true }] }), open, onEnd));
    await act(async () => {
      r.push(END);
    });
    await settle();
    // Still mounted, and the final line is announced although the throttle held it.
    expect(screen.getByTestId("tool-live-text").textContent).toBe("all done");
    expect(onEnd).not.toHaveBeenCalled();
    // Only after the hold does the turn drop it.
    await tick(1500);
    expect(onEnd).toHaveBeenCalledWith("call-1");
  });

  it("closes a stream the server did not close once the call is over", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    const onEnd = vi.fn();
    vi.useFakeTimers();
    const { rerender } = render(bubble(turn({ liveViews: [live] }), open, onEnd));
    await act(async () => {
      r.push(frame());
    });
    await settle();
    expect(screen.getByRole("img")).toBeTruthy();
    rerender(bubble(turn({ liveViews: [{ ...live, ending: true }] }), open, onEnd));
    await tick(2000); // the grace, then the abort closes the stream
    await settle();
    await tick(2000); // and the hold
    expect(onEnd).toHaveBeenCalledWith("call-1");
    expect((open.mock.calls[0][1] as AbortSignal).aborted).toBe(true);
  });

  it("a view that was already ending when it mounted never opens", async () => {
    const open = vi.fn();
    const onEnd = vi.fn();
    render(bubble(turn({ liveViews: [{ ...live, ending: true }] }), open, onEnd));
    await waitFor(() => expect(onEnd).toHaveBeenCalledWith("call-1"));
    expect(open).not.toHaveBeenCalled();
  });
});

describe("ToolLiveView in the message bubble", () => {
  function bubble(t: Turn, openLiveView?: (h: string, s: AbortSignal) => Promise<Response>) {
    return (
      <MessageBubble
        turn={t}
        detailedView={false}
        appDisplayName="Acme"
        popupCount={0}
        onInlineConnect={vi.fn()}
        openLiveView={openLiveView}
      />
    );
  }

  it("is drawn for a pending turn's live call and gone when the turn is done", async () => {
    const r = relay();
    const open = vi.fn().mockResolvedValue(r.response);
    const { rerender } = render(bubble(turn({ liveViews: [live] }), open));
    await act(async () => {
      r.push(frame());
    });
    await screen.findByRole("img", { name: "Live view of browse" });
    const signal = open.mock.calls[0][1] as AbortSignal;
    rerender(bubble(turn({ liveViews: undefined, status: "done", responseText: "ok" }), open));
    expect(screen.queryByRole("img", { name: "Live view of browse" })).toBeNull();
    expect(signal.aborted).toBe(true);
  });

  it("opens nothing without an opener or without a live call", () => {
    const open = vi.fn();
    render(bubble(turn({ liveViews: [live] })));
    render(bubble(turn(), open));
    expect(open).not.toHaveBeenCalled();
  });
});
