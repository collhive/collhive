import type { PromptHistoryItem } from "@collhive/types";
import { useEffect, useState } from "react";
import { PROMPT_HISTORY_SEARCH_DEBOUNCE_MS } from "./promptHistory";
import type { PromptHistoryApi } from "./usePromptHistory";

export interface PromptHistorySearch {
  query: string;
  setQuery: (query: string) => void;
  items: PromptHistoryItem[];
  loading: boolean;
  error: boolean;
  activeIndex: number;
  setActiveIndex: (index: number) => void;
}

/**
 * The prompt-history list's own state, shared by web, desktop and mobile:
 * while `open`, the newest prompts at once, then the search as it is typed (after
 * `PROMPT_HISTORY_SEARCH_DEBOUNCE_MS`). A superseded request is dropped. Closing and
 * reopening starts from an empty query.
 */
export function usePromptHistorySearch(
  history: Pick<PromptHistoryApi, "search">,
  open: boolean
): PromptHistorySearch {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<PromptHistoryItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const { search } = history;

  // Opening starts from nothing: no rows (or count) of an earlier opening, "loading" until
  // the first fetch lands. Done while rendering, so no frame ever shows the stale list.
  const [wasOpen, setWasOpen] = useState(false);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open) {
      setItems([]);
      setError(false);
      setActiveIndex(0);
      setLoading(true);
    }
  }

  useEffect(() => {
    if (!open) {
      setQuery("");
      return;
    }
    let cancelled = false;
    setLoading(true);
    const timer = setTimeout(
      () => {
        search(query)
          .then((found) => {
            if (cancelled) return;
            // Rows and "no longer loading" land in ONE render, never rows still marked loading.
            setItems(found);
            setError(false);
            setActiveIndex(0);
            setLoading(false);
          })
          .catch(() => {
            if (cancelled) return;
            setItems([]);
            setError(true);
            setLoading(false);
          });
      },
      query === "" ? 0 : PROMPT_HISTORY_SEARCH_DEBOUNCE_MS
    );
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [open, query, search]);

  return { query, setQuery, items, loading, error, activeIndex, setActiveIndex };
}
