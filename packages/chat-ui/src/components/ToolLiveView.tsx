import { LivePartReader, type ToolLive } from "@collhive/chat-core";
import { useEffect, useRef, useState } from "react";

/** Opens the relay for a handle. A rejection (404, 429, a network error) shows nothing. */
export type OpenLiveView = (handle: string, signal: AbortSignal) => Promise<Response>;

interface Props {
  live: ToolLive;
  open: OpenLiveView;
}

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
export default function ToolLiveView({ live, open }: Props) {
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [text, setText] = useState<string | null>(null);
  const [ended, setEnded] = useState(false);
  const [large, setLarge] = useState(false);
  const urlRef = useRef<string | null>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: `open` is the caller's stable opener; one stream per call
  useEffect(() => {
    const controller = new AbortController();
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
        const res = await open(live.handle, controller.signal);
        const body = res.body;
        if (!body) return;
        const reader = body.getReader();
        const parts = new LivePartReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done || !active) break;
          for (const part of parts.feed(value)) {
            if (!active) return;
            if (part.kind === "frame") show(part.data);
            else setText(part.text);
          }
          if (parts.ended) break;
        }
      } catch {
        // Not valid, not running any more, all viewers taken, a broken stream: no view.
      } finally {
        if (active) setEnded(true);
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
      {/* Present from the start (empty), so a line is announced as it appears or changes. */}
      <div
        aria-live="polite"
        data-testid="tool-live-text"
        style={
          shown && text
            ? { fontSize: 12, color: "var(--color-text-secondary)", marginTop: 2 }
            : undefined
        }
      >
        {shown ? (text ?? "") : ""}
      </div>
    </div>
  );
}
