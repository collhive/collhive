// Reopen the conversation the user was last in (per device) once
// the sidebar list has loaded, instead of always the most recent one, and keep
// the remembered id in step with whatever is open.
//
// One owner of the first selection: this replaces the screens' "select the
// most recent conversation on first load" effect, so the restore wins by
// construction (there is no second effect to race) and the most recent
// conversation is never shown first. It runs in an effect after the first
// render, never in a state initialiser (the server's HTML and
// the first client render are always the empty New chat).

import { ApiError } from "@collhive/api-client";
import { useEffect, useRef } from "react";
import { useAdapter } from "./adapter";
import {
  forgetLastConversation,
  NEW_CHAT_REMEMBERED,
  readLastConversation,
  rememberLastConversation,
} from "./lastConversation";

export interface LastConversationOpts {
  /** The signed-in user; nothing is read or written while null. */
  userId: string | null;
  /** The ready API client; null until the session is up. */
  client: { getConversation(id: string): Promise<unknown> } | null;
  /** The sidebar list is still loading. */
  listLoading: boolean;
  /** The loaded list, most recent first (the sidebar loads 50). */
  conversations: { id: string }[];
  selectedId: string | null;
  setSelectedId(id: string): void;
}

/** The server says this user cannot read the conversation (gone or not theirs). */
function isGone(e: unknown): boolean {
  return e instanceof ApiError && (e.status === 404 || e.status === 403);
}

export function useLastConversation(opts: LastConversationOpts): {
  settle(): void;
  leftByRemoteDelete(deletedId: string): void;
} {
  const adapter = useAdapter();
  const optsRef = useRef(opts);
  optsRef.current = opts;
  const { userId, client, listLoading, conversations, selectedId } = opts;
  // started: a restore is in flight; settled: the first selection is decided.
  // forUser: the user this mount serves; a different one later (no remount
  // between sign-outs) is not served, so nobody inherits or overwrites the
  // previous user's entry.
  // skipWrite: the next change of the open conversation is not written (a
  // fallback after a failed read, or a move forced by a delete elsewhere).
  const stateRef = useRef<{
    started: boolean;
    settled: boolean;
    forUser: string | null;
    skipWrite: boolean;
  }>({ started: false, settled: false, forUser: null, skipWrite: false });

  // biome-ignore lint/correctness/useExhaustiveDependencies: reads the latest opts through the ref; only these inputs can start it
  useEffect(() => {
    const st = stateRef.current;
    if (userId === null) return;
    st.forUser ??= userId;
    if (st.forUser !== userId) return;
    if (st.started || st.settled || listLoading || client === null) return;
    st.started = true;
    void (async () => {
      const stored = await readLastConversation(adapter, userId);
      let keepStored = false;
      const o = optsRef.current;
      // The user already chose something while the read was out (a slow secure store).
      if (st.settled || o.selectedId !== null) {
        st.settled = true;
        return;
      }
      if (stored === NEW_CHAT_REMEMBERED) {
        st.settled = true;
        return;
      }
      if (stored !== null) {
        if (o.conversations.some((c) => c.id === stored)) {
          st.settled = true;
          o.setSelectedId(stored);
          return;
        }
        // Older than the loaded list: ask for it directly rather than fall back.
        try {
          await o.client?.getConversation(stored);
          if (st.settled || optsRef.current.selectedId !== null) {
            st.settled = true;
            return;
          }
          st.settled = true;
          o.setSelectedId(stored);
          return;
        } catch (e) {
          if (isGone(e)) forgetLastConversation(adapter, userId);
          // Any other failure: the most recent opens, but the id stays stored
          // (the selection below is not written), so the next load retries.
          else keepStored = true;
        }
      }
      const latest = optsRef.current.conversations[0];
      if (st.settled || optsRef.current.selectedId !== null) {
        st.settled = true;
      } else if (latest) {
        st.settled = true;
        st.skipWrite = keepStored;
        optsRef.current.setSelectedId(latest.id);
      } else {
        // Nothing to open yet: look again when the list changes.
        st.started = false;
      }
    })();
  }, [adapter, client, listLoading, userId, conversations]);

  // Keep the remembered id in step with the open conversation (null = New chat,
  // remembered as a marker). Not before the first selection is decided, so the
  // blank New chat of a page that has not restored yet is never written.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation or the user writes
  useEffect(() => {
    const st = stateRef.current;
    if (userId === null) return;
    st.forUser ??= userId;
    if (st.forUser !== userId) return;
    if (selectedId !== null) st.settled = true;
    else if (!st.settled) return;
    if (st.skipWrite) {
      st.skipWrite = false;
      return;
    }
    rememberLastConversation(adapter, userId, selectedId);
  }, [selectedId, userId]);

  return {
    /**
     * The open conversation was deleted somewhere else and the page moves to
     * New chat: nothing is written (the device's remembered choice may be
     * another tab's), and the remembered id is forgotten only if it is the
     * deleted one, so a reload falls back to the most recent.
     */
    leftByRemoteDelete(deletedId: string) {
      const st = stateRef.current;
      const { userId: u } = optsRef.current;
      st.settled = true;
      if (u === null || st.forUser !== u) return;
      st.skipWrite = true;
      void readLastConversation(adapter, u).then((stored) => {
        if (stored === deletedId) forgetLastConversation(adapter, u);
      });
    },
    /** An explicit New chat before the restore landed: it is the user's choice, not a gap. */
    settle() {
      stateRef.current.settled = true;
      const { userId: u } = optsRef.current;
      if (u !== null && stateRef.current.forUser === u) rememberLastConversation(adapter, u, null);
    },
  };
}
