import type { createClient } from "@collhive/api-client";
import type { PromptHistoryItem } from "@collhive/types";
import { useCallback, useEffect, useRef } from "react";
import {
  PROMPT_HISTORY_SEARCH_LIMIT,
  PROMPT_HISTORY_WALK_LIMIT,
  WALK_IDLE,
  type WalkStash,
  type WalkState,
  type WalkStep,
  walkBack,
  walkForward,
} from "./promptHistory";

type Client = ReturnType<typeof createClient> | null;

export interface PromptHistoryApi {
  /** Whether there is anything to ask: a client and at least one selected persona. */
  available: boolean;
  /** The caller's prompts matching *query* (blank = newest first), for the search list. */
  search: (query: string) => Promise<PromptHistoryItem[]>;
  /**
   * ↑: loads the history when a walk starts, then steps back. `null` = nothing to step to,
   * or `isCurrent()` turned false while the history loaded (the composer was typed into).
   */
  back: (current: WalkStash, isCurrent?: () => boolean) => Promise<WalkStep | null>;
  /** ↓: steps forward, or restores the pre-walk text past the newest. `null` = not walking. */
  forward: () => WalkStep | null;
  /** Ends the walk (the text was edited, the conversation or selection changed). */
  reset: () => void;
  /** Whether a walk is under way. */
  walking: () => boolean;
}

/**
 * The composer's prompt history for the personas selected now: the
 * list for the ↑/↓ walk (fetched when a walk starts, so a prompt sent a moment ago
 * is in it) and the search the history list runs. Shared by web, desktop and mobile.
 * The walk is shell-style — see `promptHistory.ts` for the pure rules.
 */
export function usePromptHistory(client: Client, personaIds: readonly string[]): PromptHistoryApi {
  const key = personaIds.join(",");
  const idsRef = useRef<string[]>([]);
  idsRef.current = [...personaIds];
  const entriesRef = useRef<PromptHistoryItem[]>([]);
  const stateRef = useRef<WalkState>(WALK_IDLE);
  // Bumped by reset(): a load that finishes after it belongs to a walk that ended.
  const generationRef = useRef(0);

  const reset = useCallback(() => {
    generationRef.current += 1;
    stateRef.current = WALK_IDLE;
    entriesRef.current = [];
  }, []);

  // A different selection is a different history.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the selection key is the trigger
  useEffect(() => {
    reset();
  }, [key, client, reset]);

  const available = client !== null && personaIds.length > 0;

  const search = useCallback(
    async (query: string) => {
      if (!client || key === "") return [];
      const out = await client.getPromptHistory({
        personaIds: key.split(","),
        q: query.trim() || undefined,
        limit: PROMPT_HISTORY_SEARCH_LIMIT,
      });
      return out.items;
    },
    [client, key]
  );

  const back = useCallback(
    async (current: WalkStash, isCurrent: () => boolean = () => true) => {
      if (!client || idsRef.current.length === 0) return null;
      const generation = generationRef.current;
      if (stateRef.current.index < 0) {
        const out = await client.getPromptHistory({
          personaIds: idsRef.current,
          limit: PROMPT_HISTORY_WALK_LIMIT,
        });
        if (generation !== generationRef.current || !isCurrent()) return null;
        entriesRef.current = out.items;
      }
      const step = walkBack(stateRef.current, entriesRef.current, current);
      if (step) stateRef.current = step.state;
      return step;
    },
    [client]
  );

  const forward = useCallback(() => {
    const step = walkForward(stateRef.current, entriesRef.current);
    if (step) stateRef.current = step.state;
    return step;
  }, []);

  const walking = useCallback(() => stateRef.current.index >= 0, []);

  return { available, search, back, forward, reset, walking };
}
