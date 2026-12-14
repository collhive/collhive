import type { createClient } from "@collhive/api-client";
import type { ConversationDetail } from "@collhive/types";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  cacheConversationDetail,
  dropCachedConversation,
  peekCachedConversation,
  touchCachedConversation,
} from "./conversationCache";
import { isFinalReadFailure, READ_FAILING_NOTICE_MS, readRetryDelayMs } from "./readRetry";

type Client = ReturnType<typeof createClient> | null;

interface UseConversationResult {
  /**
   * The open conversation's detail. On a cache hit (`fromCache`) it is the
   * cached read until the fresh one lands, then the fresh one.
   */
  detail: ConversationDetail | null;
  /** True only while a conversation with nothing cached to paint is being read. */
  loading: boolean;
  /**
   * `detail` is the cached read of a conversation opened earlier in
   * this session and the full re-read has not landed (it may have failed). The
   * shell paints from the cache once, holds Send while this is true, and does
   * everything it does on a fresh read (hydrating turns, following an
   * `active_turn`) only when this is false.
   */
  fromCache: boolean;
  /**
   * `fromCache`, and the re-read has been failing for over 3 s (it is retried
   * by itself with backoff): the shell says why Send is held.
   */
  refreshFailing: boolean;
  /**
   * The id whose re-read the server refused for good (404 or 403) while its
   * cached paint was showing. The shell clears the turns it painted, as it
   * does for a conversation that was never cached. Null otherwise.
   */
  goneId: string | null;
  /**
   * Re-read the open conversation (e.g. after its persona selection was
   * re-picked) without clearing the current detail first, so
   * the screen does not flash its loading state. A failed re-read keeps
   * the detail it had.
   */
  refetch: () => Promise<void>;
}

export function useConversation(
  client: Client,
  conversationId: string | null
): UseConversationResult {
  const [detail, setDetail] = useState<ConversationDetail | null>(null);
  const [loading, setLoading] = useState(false);
  // The id whose fresh read has landed; null from the moment the open
  // conversation changes. A conversation with a cache entry and no fresh read
  // yet is painted from the cache.
  const [readId, setReadId] = useState<string | null>(null);
  const [refreshFailing, setRefreshFailing] = useState(false);
  const [goneId, setGoneId] = useState<string | null>(null);
  const readIdRef = useRef<string | null>(null);
  const openIdRef = useRef<string | null>(null);
  openIdRef.current = conversationId;
  const prevIdRef = useRef<string | null>(null);

  // Derived while rendering, so the cached paint is in the same render as the
  // switch (no frame of "nothing" between). Nothing is cached on the server or
  // in a first client render, so this is the same on both.
  const cached =
    conversationId !== null && readId !== conversationId
      ? peekCachedConversation(conversationId)
      : null;

  useEffect(() => {
    if (!client || conversationId === null) {
      prevIdRef.current = conversationId;
      readIdRef.current = null;
      setDetail(null);
      setReadId(null);
      return;
    }
    if (prevIdRef.current !== conversationId) {
      prevIdRef.current = conversationId;
      readIdRef.current = null;
      setReadId(null);
      setGoneId(null);
    }
    // A cache hit: something to paint and no fresh read of this id yet. A new
    // client for the open conversation (readId already set) is not one.
    const hit =
      readIdRef.current !== conversationId && peekCachedConversation(conversationId) !== null;
    if (hit) {
      touchCachedConversation(conversationId);
      setLoading(false);
    } else {
      setLoading(true);
    }
    let cancelled = false;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let noticeTimer: ReturnType<typeof setTimeout> | undefined;
    const read = (attempt: number) => {
      client
        .getConversation(conversationId)
        .then((fresh) => {
          if (cancelled) return;
          clearTimeout(noticeTimer);
          cacheConversationDetail(fresh);
          readIdRef.current = conversationId;
          setDetail(fresh);
          setReadId(conversationId);
          setRefreshFailing(false);
          setLoading(false);
        })
        .catch((err: unknown) => {
          if (cancelled) return;
          if (hit && isFinalReadFailure(err)) {
            // Gone or no longer allowed: nothing to paint from, nothing to
            // wait for. Today's miss behaviour; Send is not held.
            dropCachedConversation(conversationId);
            readIdRef.current = conversationId;
            setDetail(null);
            setReadId(conversationId);
            setGoneId(conversationId);
            setLoading(false);
            return;
          }
          if (!hit) {
            // Nothing was painted from the cache: nothing to show.
            setDetail(null);
            setLoading(false);
            return;
          }
          // A failed read keeps the cached paint and the hold, and is tried
          // again: 1 s, 2 s, 4 s, then every 10 s, until it lands or the
          // employee leaves.
          noticeTimer ??= setTimeout(() => setRefreshFailing(true), READ_FAILING_NOTICE_MS);
          retryTimer = setTimeout(() => {
            // A refetch may have landed meanwhile.
            if (readIdRef.current !== conversationId) read(attempt + 1);
          }, readRetryDelayMs(attempt));
        });
    };
    read(0);
    return () => {
      cancelled = true;
      clearTimeout(retryTimer);
      clearTimeout(noticeTimer);
      setRefreshFailing(false);
    };
  }, [client, conversationId]);

  const refetch = useCallback(async () => {
    if (!client || conversationId === null) return;
    try {
      const fresh = await client.getConversation(conversationId);
      // Ignore a reply for a conversation the screen has since left.
      if (openIdRef.current !== conversationId) return;
      cacheConversationDetail(fresh);
      readIdRef.current = conversationId;
      setDetail(fresh);
      setReadId(conversationId);
    } catch {
      // keep the detail we had
    }
  }, [client, conversationId]);

  return {
    // Only ever this conversation's: the state still holds the previous one's
    // until its read lands.
    detail: cached ? cached.detail : detail?.id === conversationId ? detail : null,
    loading,
    fromCache: cached !== null,
    refreshFailing: cached !== null && refreshFailing,
    goneId: goneId === conversationId ? goneId : null,
    refetch,
  };
}
