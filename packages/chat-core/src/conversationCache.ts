import type { ConversationDetail } from "@collhive/types";
import type { Turn } from "./types";

/**
 * An in-memory cache of the conversations this session opened, so
 * switching back to one paints at once instead of showing "Loading
 * conversation…". It is only ever a first paint: every open still re-reads the
 * whole conversation from the server, and that result replaces both the screen
 * and the entry.
 *
 * Memory only, never persisted (a detail carries message text and image
 * payloads). Scoped to the signed-in user: emptied at sign-out and whenever the
 * user changes. Module state, empty at load, so a server render and the first
 * client render both see an empty cache.
 */

/** How many conversations the cache holds; the least recently opened is dropped first. */
export const CONVERSATION_CACHE_MAX = 10;

export type CachedConversation = {
  /** The last `ConversationDetail` read from the server for this id. */
  detail: ConversationDetail;
  /**
   * The engine's settled turns as the employee last saw them, taken when they
   * switched away (so a reply that finished while it was open is not missing on
   * return). Null until a switch away; then painted instead of `detail.messages`.
   */
  turns: Turn[] | null;
};

// Map insertion order is the recency order: the first key is the least recently opened.
const entries = new Map<string, CachedConversation>();
let cacheUserId: string | null = null;

/**
 * Name the signed-in user; entries are emptied when it changes to a different
 * user. "Unknown" (null, an engine that has not heard /api/me yet) changes
 * nothing: a sign-out empties the cache itself, and an expired session that a
 * different user then signs in on is caught here, by the ids differing.
 */
export function setConversationCacheUser(userId: string | null): void {
  if (userId === null || userId === cacheUserId) return;
  if (cacheUserId !== null) entries.clear();
  cacheUserId = userId;
}

/** Forget every entry but keep whose cache it is (every conversation was deleted). */
export function clearConversationEntries(): void {
  entries.clear();
}

/** Sign-out: forget everything cached, and whose it was. */
export function clearConversationCache(): void {
  entries.clear();
  cacheUserId = null;
}

/** The entry for an id, without counting as an open. */
export function peekCachedConversation(id: string): CachedConversation | null {
  return entries.get(id) ?? null;
}

/** Count an open: the id becomes the most recently opened. */
export function touchCachedConversation(id: string): void {
  const entry = entries.get(id);
  if (!entry) return;
  entries.delete(id);
  entries.set(id, entry);
}

/** Keep the server's latest read of a conversation (most recently opened); drops any older turn snapshot. */
export function cacheConversationDetail(detail: ConversationDetail): void {
  entries.delete(detail.id);
  entries.set(detail.id, { detail, turns: null });
  while (entries.size > CONVERSATION_CACHE_MAX) {
    const oldest = entries.keys().next();
    if (oldest.done) break;
    entries.delete(oldest.value);
  }
}

/**
 * The turns that are settled and so safe to paint again: the leading run of
 * answered or failed turns. A pending, streaming, paused or still-running turn
 * and everything after it is left out; the fresh read and the reattach own it.
 */
export function settledTurns(turns: Turn[]): Turn[] {
  const out: Turn[] = [];
  for (const t of turns) {
    if ((t.status !== "done" && t.status !== "error") || t.stillRunning) break;
    out.push(t);
  }
  return out;
}

/** Record the turns on screen as an entry's snapshot. Only an entry already cached takes one. */
export function cacheConversationTurns(id: string, turns: Turn[]): void {
  const entry = entries.get(id);
  if (!entry) return;
  entry.turns = settledTurns(turns);
}

/** A conversation was deleted: it can no longer be painted. */
export function dropCachedConversation(id: string): void {
  entries.delete(id);
}

/**
 * The conversation's saved draft changed (saved, discarded
 * or cleared by a send), so the cached read must not bring the old one back when
 * the employee switches to it again. Only an entry already cached takes it; its
 * recency and turn snapshot stay as they were.
 */
export function setCachedDraft(id: string, draft: ConversationDetail["draft"]): void {
  const entry = entries.get(id);
  if (!entry) return;
  entry.detail = { ...entry.detail, draft: draft ?? null };
}
