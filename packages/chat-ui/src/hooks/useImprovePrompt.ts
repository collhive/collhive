import type { PromptImprovementOut } from "@collhive/types";
import { useCallback, useEffect, useRef, useState } from "react";

/** Where the "Improve my prompt" panel stands. */
export type ImprovePhase =
  | { kind: "idle" }
  | { kind: "running" }
  | { kind: "result"; result: PromptImprovementOut; draft: string }
  | { kind: "error"; message: string; draft: string };

const IDLE: ImprovePhase = { kind: "idle" };

const GENERIC_FAILURE = "The prompt could not be improved right now. Try again in a moment.";

const REFUSALS: Record<string, string> = {
  prompt_too_long: "This prompt is too long to improve.",
  improvement_running: "A suggestion is already being written. Try again in a moment.",
  prompt_improvement_off: "Improving a prompt is not available.",
  skill_not_invocable: "That skill is not available here.",
};

/** What a refused or failed call says: the server's own reason when it named one, else one generic sentence. */
export function improveErrorMessage(err: unknown): string {
  const code = (err as { detail?: { code?: unknown } } | null)?.detail?.code;
  return (typeof code === "string" ? REFUSALS[code] : undefined) ?? GENERIC_FAILURE;
}

/** Whether the model kept the draft as it was ("Your prompt is already clear."). */
export function isUnchanged(result: PromptImprovementOut, draft: string): boolean {
  return (
    !result.blocked &&
    (result.changes ?? []).length === 0 &&
    (result.rewrite ?? "").trim() === draft.trim()
  );
}

/**
 * The state of one composer's "Improve my prompt": a call is made on the draft (never
 * while another runs), its result waits in a panel until the person uses it or keeps their own,
 * and a result arriving after the panel was closed is dropped. After Use the draft that was
 * replaced is remembered for Undo, until the next send (the host calls `clearUndo`).
 * Nothing here stores or sends the draft anywhere but the one call.
 */
export function useImprovePrompt(improve: (draft: string) => Promise<PromptImprovementOut>) {
  const [phase, setPhase] = useState<ImprovePhase>(IDLE);
  const [undoText, setUndoText] = useState<string | null>(null);
  // Which call the screen waits for: a close (or a newer call) makes an older one stale.
  const generation = useRef(0);
  const running = useRef(false);
  const improveRef = useRef(improve);
  improveRef.current = improve;
  const mounted = useRef(true);
  useEffect(
    () => () => {
      mounted.current = false;
    },
    []
  );

  const run = useCallback(async (draft: string) => {
    if (running.current || draft.trim() === "") return;
    running.current = true;
    const mine = ++generation.current;
    setPhase({ kind: "running" });
    try {
      const result = await improveRef.current(draft);
      if (mounted.current && generation.current === mine) {
        setPhase({ kind: "result", result, draft });
      }
    } catch (err) {
      if (mounted.current && generation.current === mine) {
        setPhase({ kind: "error", message: improveErrorMessage(err), draft });
      }
    } finally {
      if (generation.current === mine) running.current = false;
    }
  }, []);

  /** Closes the panel; a call still running is dropped when it ends. */
  const close = useCallback(() => {
    generation.current += 1;
    running.current = false;
    setPhase(IDLE);
  }, []);

  const rememberUndo = useCallback((previous: string) => setUndoText(previous), []);
  const clearUndo = useCallback(() => setUndoText(null), []);

  return { phase, run, close, undoText, rememberUndo, clearUndo };
}
