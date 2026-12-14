import { useEffect, useRef, useState } from "react";

type Pending = { current: { kind: "frame" | "timer"; id: number } | null };

function cancelPending(ref: Pending): void {
  const p = ref.current;
  if (p === null) return;
  if (p.kind === "frame") cancelAnimationFrame(p.id);
  else clearTimeout(p.id);
  ref.current = null;
}

/**
 * `text`, but while `active` (an answer streaming in) it changes at most once
 * per animation frame, however many chunks arrive between two frames — the
 * Markdown re-parse then runs at screen rate, not chunk rate. The
 * first text of an answer is shown at once. With `minIntervalMs` it also waits
 * until that long after the last change (a costlier parse is paid less often).
 * Not active: always the current text, with no lag (a finished answer, a
 * reloaded one, a test).
 */
export function useFrameThrottledText(text: string, active: boolean, minIntervalMs = 0): string {
  const [shown, setShown] = useState(text);
  const latest = useRef(text);
  latest.current = text;
  const pending = useRef<{ kind: "frame" | "timer"; id: number } | null>(null);
  const lastChange = useRef(0);

  useEffect(() => {
    // Not streaming, or nothing drawn yet (the first text appears at once).
    if (!active || shown === "") {
      cancelPending(pending);
      lastChange.current = Date.now();
      setShown(text);
      return;
    }
    // Nothing new to show, or a change is already waiting (it reads the latest text).
    if (text === shown || pending.current !== null) return;
    const apply = () => {
      pending.current = null;
      lastChange.current = Date.now();
      setShown(latest.current);
    };
    const wait = minIntervalMs - (Date.now() - lastChange.current);
    pending.current =
      wait > 0
        ? { kind: "timer", id: window.setTimeout(apply, wait) }
        : { kind: "frame", id: requestAnimationFrame(apply) };
  }, [text, active, shown, minIntervalMs]);

  useEffect(() => () => cancelPending(pending), []);

  // Not active: the text itself, so a finished answer never shows a stale frame.
  return active && shown !== "" ? shown : text;
}
