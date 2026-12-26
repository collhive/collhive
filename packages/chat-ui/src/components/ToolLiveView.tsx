import { LivePartReader, openLiveViewRetrying, type ToolLive } from "@collhive/chat-core";
import { useEffect, useRef, useState } from "react";

/** Opens the relay for a handle. A rejection (404, 429, a network error) shows nothing. */
export type OpenLiveView = (handle: string, signal: AbortSignal) => Promise<Response>;

interface Props {
  live: ToolLive;
  open: OpenLiveView;
  /** The view's stream ended (the call is over): lets the turn drop the entry. */
  onEnded?: (callId: string) => void;
  /** How long to keep asking for a stream that is not there (default: the chat's window). */
  retryBoundMs?: number;
}

/** The polite region announces at most about once a second; every line is shown at once. */
export const LIVE_VIEW_ANNOUNCE_MS = 1000;
/** A call that is over has its stream closed by the server at once; if it is not, we do it. */
export const LIVE_VIEW_ENDING_GRACE_MS = 2000;

/**
 * The live view of a running tool call: the latest picture and the latest status line,
 * under a "Live view" label. Nothing at all is drawn until the first picture or line has
 * arrived, and again once the view ends (the call ended, the relay refused: 404 or 429, or
 * the connection failed): a missing view is never an error and shows no toast. Only the
 * newest picture is held (one object URL, revoked when the next arrives and on unmount).
 * The picture is a button that enlarges it in place (keyboard reachable, `aria-expanded`);
 * the line sits in a polite live region that exists from the start, so it is announced as it
 * changes. The fetch is aborted when the call's view goes away (the call or turn ended, or
 * the component unmounts).
 */
export default function ToolLiveView({ live, open, onEnded, retryBoundMs }: Props) {
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [text, setText] = useState<string | null>(null);
  const [ended, setEnded] = useState(false);
  const [large, setLarge] = useState(false);
  const [announced, setAnnounced] = useState("");
  const urlRef = useRef<string | null>(null);
  const endedRef = useRef(onEnded);
  endedRef.current = onEnded;
  const latestText = useRef<string | null>(null);
  const lastAnnounce = useRef(0);
  const announceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const endTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const controllerRef = useRef<AbortController | null>(null);
  const endingRef = useRef(live.ending === true);
  endingRef.current = live.ending === true;

  // The latest line, announced at once if the region has been quiet for a second, else when
  // the second is up (only the newest line then; the ones in between were still shown).
  useEffect(() => {
    latestText.current = text;
    if (text === null || announceTimer.current) return;
    const quietFor = Date.now() - lastAnnounce.current;
    const flush = () => {
      announceTimer.current = null;
      lastAnnounce.current = Date.now();
      setAnnounced(latestText.current ?? "");
    };
    if (quietFor >= LIVE_VIEW_ANNOUNCE_MS) flush();
    else announceTimer.current = setTimeout(flush, LIVE_VIEW_ANNOUNCE_MS - quietFor);
  }, [text]);
  useEffect(
    () => () => {
      if (announceTimer.current) clearTimeout(announceTimer.current);
      if (endTimer.current) clearTimeout(endTimer.current);
    },
    []
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: `open` is the caller's stable opener; one stream per call
  useEffect(() => {
    const controller = new AbortController();
    controllerRef.current = controller;
    let active = true;
    const show = (data: Uint8Array) => {
      const next = URL.createObjectURL(new Blob([data as BlobPart], { type: "image/jpeg" }));
      const previous = urlRef.current;
      urlRef.current = next;
      setFrameUrl(next);
      if (previous) URL.revokeObjectURL(previous);
    };
    (async () => {
      try {
        // The call was over before the view could open: nothing to show, let the turn go.
        if (endingRef.current) return;
        const res = await openLiveViewRetrying(open, live.handle, controller.signal, {
          ...(retryBoundMs !== undefined ? { boundMs: retryBoundMs } : {}),
        });
        const body = res.body;
        if (!body) return;
        const reader = body.getReader();
        // An abort ends the read at once, whatever the transport does with its own signal.
        controller.signal.addEventListener(
          "abort",
          () => {
            reader.cancel().catch(() => {});
          },
          { once: true }
        );
        const parts = new LivePartReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done || !active) break;
          for (const part of parts.feed(value)) {
            if (!active) return;
            if (part.kind === "frame") show(part.data);
            else {
              // Held now, not after the next render: the end of the stream may follow before
              // the render that would copy it, and the final line must still be announced.
              latestText.current = part.text;
              setText(part.text);
            }
          }
          if (parts.ended) break;
        }
      } catch {
        // Not valid, not running any more, all viewers taken, a broken stream: no view.
      } finally {
        // Whatever ended it, let go of the connection (and the user's relay slot) now.
        controller.abort();
        if (active) {
          // The last line is announced even if the throttle was holding it back.
          if (announceTimer.current) {
            clearTimeout(announceTimer.current);
            announceTimer.current = null;
          }
          if (latestText.current !== null) setAnnounced(latestText.current);
          setEnded(true);
          // The region stays for a moment so the final line is heard, then the turn drops us.
          const wait = latestText.current !== null ? LIVE_VIEW_ANNOUNCE_MS * 1.5 : 0;
          endTimer.current = setTimeout(() => endedRef.current?.(live.callId), wait);
        }
      }
    })();
    return () => {
      active = false;
      controller.abort();
      if (urlRef.current) {
        URL.revokeObjectURL(urlRef.current);
        urlRef.current = null;
      }
    };
  }, [live.handle, live.callId]);

  // The call is over: its stream closes by itself; if it somehow does not, close it, so the
  // view ends (and announces its final line) and the turn can drop the entry.
  const ending = live.ending === true;
  useEffect(() => {
    if (!ending) return;
    const timer = setTimeout(() => controllerRef.current?.abort(), LIVE_VIEW_ENDING_GRACE_MS);
    return () => clearTimeout(timer);
  }, [ending]);

  const shown = !ended && (frameUrl !== null || text !== null);
  return (
    <div data-testid="tool-live-view" data-call-id={live.callId}>
      {shown && (
        <section
          aria-label={`Live view of ${live.tool}`}
          style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 4 }}
        >
          <span
            style={{
              fontSize: 11,
              letterSpacing: "0.04em",
              textTransform: "uppercase",
              color: "var(--color-text-secondary)",
            }}
          >
            Live view
          </span>
          {frameUrl && (
            <button
              type="button"
              onClick={() => setLarge((v) => !v)}
              aria-expanded={large}
              aria-label={`${large ? "Make smaller" : "Enlarge"} the live view of ${live.tool}`}
              style={{
                padding: 0,
                border: "1px solid var(--color-border-dark)",
                background: "none",
                cursor: large ? "zoom-out" : "zoom-in",
                alignSelf: "flex-start",
                maxWidth: "100%",
              }}
            >
              <img
                src={frameUrl}
                alt={`Live view of ${live.tool}`}
                style={{
                  display: "block",
                  maxWidth: large ? "100%" : 360,
                  maxHeight: large ? 720 : 240,
                  objectFit: "contain",
                }}
              />
            </button>
          )}
        </section>
      )}
      {shown && text && (
        <div
          aria-hidden="true"
          data-testid="tool-live-line"
          style={{ fontSize: 12, color: "var(--color-text-secondary)", marginTop: 2 }}
        >
          {text}
        </div>
      )}
      {/* Present from the start (empty) so announcements are picked up; throttled, and the
          visible line above is hidden from assistive technology so nothing is read twice. */}
      <div
        aria-live="polite"
        data-testid="tool-live-text"
        style={{
          position: "absolute",
          width: 1,
          height: 1,
          overflow: "hidden",
          clip: "rect(0 0 0 0)",
          whiteSpace: "nowrap",
        }}
      >
        {announced}
      </div>
    </div>
  );
}
