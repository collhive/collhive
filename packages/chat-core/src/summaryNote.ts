import { useCallback, useEffect, useRef, useState } from "react";

/**
 * The thread's quiet line when older messages were summarised,
 * and the control that reveals the summary the model is given in their place.
 * One copy for web, desktop and mobile.
 */
export const SUMMARY_NOTE_TEXT = "Earlier messages were summarised to keep this conversation going";
export const SUMMARY_SHOW_LABEL = "Show summary";
export const SUMMARY_HIDE_LABEL = "Hide summary";
export const SUMMARY_LOADING_TEXT = "Loading the summary…";
export const SUMMARY_EMPTY_TEXT = "No summary of the latest run yet.";
export const SUMMARY_ERROR_TEXT = "The summary could not be loaded.";

export type SummaryToggle = {
  open: boolean;
  status: "idle" | "loading" | "ready" | "empty" | "error";
  text: string | null;
  toggle: () => void;
};

/**
 * "Show summary" state: opening reads the summary from the server (never kept
 * between openings, so a later update is always what is shown), and while it is
 * open a new `version` (the engine's `summaryVersion`, moved by every
 * `summarised` frame) reads it again. A read that finishes after the line was
 * closed, or after a newer read began, is dropped.
 */
export function useSummaryToggle(load: () => Promise<string>, version = 0): SummaryToggle {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<SummaryToggle["status"]>("idle");
  const [text, setText] = useState<string | null>(null);
  const readId = useRef(0);
  const loadRef = useRef(load);
  loadRef.current = load;

  // biome-ignore lint/correctness/useExhaustiveDependencies: `version` is the trigger, `load` is read through a ref.
  useEffect(() => {
    if (!open) return;
    const id = ++readId.current;
    setStatus("loading");
    loadRef.current().then(
      (value) => {
        if (readId.current !== id) return;
        setText(value);
        setStatus("ready");
      },
      (error: unknown) => {
        if (readId.current !== id) return;
        // A 404 is "no summary (of the latest run) yet": nothing failed.
        const notFound = (error as { status?: unknown } | null)?.status === 404;
        setStatus(notFound ? "empty" : "error");
      }
    );
    return () => {
      // A stale read finishing later must not land.
      readId.current++;
    };
  }, [open, version]);

  const toggle = useCallback(() => {
    setOpen((was) => {
      if (was) {
        setStatus("idle");
        setText(null);
      }
      return !was;
    });
  }, []);

  return { open, status, text, toggle };
}
