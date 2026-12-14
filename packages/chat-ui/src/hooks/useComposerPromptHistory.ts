import {
  caretOnFirstLine,
  caretOnLastLine,
  type InvocableSkill,
  type InvokedSkill,
  type PromptHistoryApi,
  type PromptHistorySearch,
  restorableSkill,
  usePromptHistorySearch,
  type WalkStep,
} from "@collhive/chat-core";
import type { PromptHistoryItem } from "@collhive/types";
import type React from "react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

interface Options {
  history: PromptHistoryApi;
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  inputText: string;
  setInputText: (text: string) => void;
  invokedSkill: InvokedSkill | null;
  setInvokedSkill: (skill: InvokedSkill | null) => void;
  /** The `/` picker's own rows: a recalled skill comes back only if it is one of them. */
  invocable: readonly InvocableSkill[];
  /** The composer can take text (a persona is selected and nothing blocks it). */
  enabled: boolean;
}

export interface ComposerPromptHistory extends PromptHistorySearch {
  open: boolean;
  openPanel: () => void;
  closePanel: () => void;
  togglePanel: () => void;
  pick: (item: PromptHistoryItem) => void;
  /** The recalled prompt's skill chip, when it is still invocable here (for the row's label). */
  skillOf: (item: PromptHistoryItem) => InvokedSkill | null;
  /** ↑/↓ of the composer (shell-style walk); true when the key was taken. */
  handleWalkKey: (e: React.KeyboardEvent<HTMLTextAreaElement>) => boolean;
  /** Ends a walk under way: the box was typed into, a prompt was sent, the conversation changed. */
  endWalk: () => void;
}

/**
 * The composer's prompt history as the chat screen drives it: the
 * ↑/↓ walk (caret on the first/last line only, `/` picker and ghost keys decided
 * before it by the caller) and the searchable list (Ctrl/Cmd+K or its button).
 * Recalled text goes through `setInputText`; a recalled prompt that ran a skill
 * gets its chip back only when `invocable` still offers it.
 */
export function useComposerPromptHistory(opts: Options): ComposerPromptHistory {
  const { history, textareaRef, setInputText, setInvokedSkill, invocable, enabled } = opts;
  const optsRef = useRef(opts);
  optsRef.current = opts;

  const [open, setOpen] = useState(false);
  const list = usePromptHistorySearch(history, open);
  // Where the caret goes once a recalled prompt is in the box: the start after ↑ (so ↑
  // again keeps walking on a multi-line prompt), the end after ↓ and after a pick.
  const [caret, setCaret] = useState<{ at: "start" | "end"; n: number } | null>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: runs once per recalled prompt
  useLayoutEffect(() => {
    const ta = textareaRef.current;
    if (!caret || !ta) return;
    const pos = caret.at === "start" ? 0 : ta.value.length;
    ta.setSelectionRange(pos, pos);
  }, [caret]);

  // The text this hook last put in the box. Read at key time only (never in an effect): if the
  // box holds anything else when a walk key arrives, the walk was ended by some other path
  // (a send, a quick-send, a draft) and a new one starts.
  const appliedRef = useRef<string | null>(null);

  const applyEntry = useCallback(
    (text: string, skill: InvokedSkill | null, at: "start" | "end") => {
      appliedRef.current = text;
      setInputText(text);
      setInvokedSkill(skill);
      setCaret((c) => ({ at, n: (c?.n ?? 0) + 1 }));
    },
    [setInputText, setInvokedSkill]
  );

  const applyStep = useCallback(
    (step: WalkStep, at: "start" | "end") => {
      if (step.kind === "restore") applyEntry(step.stash.text, step.stash.skill, "end");
      else
        applyEntry(
          step.item.text,
          restorableSkill(step.item.skill_id, optsRef.current.invocable),
          at
        );
    },
    [applyEntry]
  );

  const handleWalkKey = useCallback(
    (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
      const { available, back, forward } = history;
      if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return false;
      if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.nativeEvent.isComposing) {
        return false;
      }
      if (!enabled || !available) return false;
      const ta = e.currentTarget;
      if (history.walking() && ta.value !== appliedRef.current) history.reset();
      if (e.key === "ArrowUp") {
        if (!caretOnFirstLine(ta.value, ta.selectionStart, ta.selectionEnd)) return false;
        e.preventDefault();
        const valueAtKey = ta.value;
        // Typing while the history loads wins: the recalled prompt is dropped.
        void back(
          { text: valueAtKey, skill: optsRef.current.invokedSkill },
          () => textareaRef.current?.value === valueAtKey
        )
          .then((step) => {
            if (step) applyStep(step, "start");
          })
          .catch(() => {
            // The history could not be loaded: the key does nothing.
          });
        return true;
      }
      if (!caretOnLastLine(ta.value, ta.selectionStart, ta.selectionEnd)) return false;
      const step = forward();
      if (!step) return false;
      e.preventDefault();
      applyStep(step, "end");
      return true;
    },
    [history, enabled, applyStep, textareaRef]
  );

  const closePanel = useCallback(() => {
    setOpen(false);
    textareaRef.current?.focus();
  }, [textareaRef]);

  const openPanel = useCallback(() => {
    if (!enabled || !history.available) return;
    history.reset();
    setOpen(true);
  }, [enabled, history]);

  const togglePanel = useCallback(() => {
    if (open) closePanel();
    else openPanel();
  }, [open, closePanel, openPanel]);

  // A different selection or a composer that cannot take text closes the list.
  useEffect(() => {
    if (open && (!enabled || !history.available)) setOpen(false);
  }, [open, enabled, history.available]);

  const pick = useCallback(
    (item: PromptHistoryItem) => {
      history.reset();
      setOpen(false);
      applyEntry(item.text, restorableSkill(item.skill_id, optsRef.current.invocable), "end");
      textareaRef.current?.focus();
    },
    [history, applyEntry, textareaRef]
  );

  const skillOf = useCallback(
    (item: PromptHistoryItem) => restorableSkill(item.skill_id, invocable),
    [invocable]
  );

  return {
    open,
    ...list,
    openPanel,
    closePanel,
    togglePanel,
    pick,
    skillOf,
    handleWalkKey,
    endWalk: history.reset,
  };
}
