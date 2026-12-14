import type { Page } from "@playwright/test";

/**
 * Read-only capture of every frame the real employee-chat WebSocket
 * (`/ws/chat`, `packages/api-client/src/chat.ts::connectChat`) receives —
 * the browser-level equivalent of reading `audit_trace_events` off the wire
 * instead of the database, so a spec can assert on the SERVER's own
 * `trace_event` frames (e.g. `group_routed`'s persona/skill payload) without a second, parallel route into the backend.
 *
 * Deliberately the READ-ONLY half of the pattern
 * `apps/admin/e2e/fixtures/wsAction.ts` uses for the admin-agent socket: that
 * fixture ALSO dispatches a synthetic `message` event to INJECT a frame
 * (the admin harness has no LLM, so the backend never has anything real to
 * push). This harness DOES have a real (mocked) LLM behind a
 * real turn, so there is nothing to inject — this
 * only listens. `addEventListener("message", ...)` is used rather than
 * overriding `ws.onmessage` (what `wsAction.ts` doesn't need to avoid,
 * since it never lets the real app's own handler run) so the real client
 * code's own frame handling is completely undisturbed; both listeners fire
 * on every frame, independently.
 */
export async function installChatSocketCapture(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const w = window as unknown as { __e2eChatFrames?: unknown[] };
    w.__e2eChatFrames = [];
    const OriginalWebSocket = window.WebSocket;
    class CapturingWebSocket extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (String(url).includes("/ws/chat")) {
          this.addEventListener("message", (event) => {
            try {
              w.__e2eChatFrames?.push(JSON.parse((event as MessageEvent).data as string));
            } catch {
              // ignore malformed frame — not this fixture's concern
            }
          });
        }
      }
    }
    // Cast rather than `@ts-expect-error` — see `wsAction.ts`'s identical
    // comment on the identical assignment for why a cast is more portable
    // across TS/lib versions than a directive that can flip between
    // "needed" and "unused".
    (window as unknown as { WebSocket: typeof WebSocket }).WebSocket = CapturingWebSocket;
  });
}

/** Every frame captured on the `/ws/chat` socket so far, in receipt order. */
export async function getCapturedChatFrames(page: Page): Promise<unknown[]> {
  return page.evaluate(
    () => (window as unknown as { __e2eChatFrames?: unknown[] }).__e2eChatFrames ?? []
  );
}

/** One captured `trace_event` frame's shape (`backend/api/chat.py::_send_trace_frame`). */
export interface CapturedTraceEventFrame {
  type: "trace_event";
  event_type: string;
  sequence: number;
  actor: string;
  payload: Record<string, unknown>;
}

function isTraceEventFrame(frame: unknown): frame is CapturedTraceEventFrame {
  return (
    typeof frame === "object" &&
    frame !== null &&
    (frame as { type?: unknown }).type === "trace_event"
  );
}

/** Every captured `trace_event` frame whose `event_type` matches, in receipt order. */
export async function getCapturedTraceEvents(
  page: Page,
  eventType: string
): Promise<CapturedTraceEventFrame[]> {
  const frames = await getCapturedChatFrames(page);
  return frames.filter(isTraceEventFrame).filter((f) => f.event_type === eventType);
}
