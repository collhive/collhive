"use client";

import type {
  AdminAgentConnection,
  AgentTraceEvent as ApiAgentTraceEvent,
} from "@collhive/api-client";
import { newId } from "@collhive/chat-ui";
import type { AgentAction } from "@collhive/types";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAgentActions } from "@/hooks/useAgentActions";
import { useAuth } from "@/lib/auth";
import { useClient } from "@/lib/client";
import { downloadBlob } from "@/lib/definitions";
import type { AdminFileChip, AdminTurn } from "./adminTurn";
import { chipOf, hydrateTurns } from "./hydrateTurns";

/** Where the panel's socket stands: opening (or reopening), open, or given up on. */
export type AdminAgentConnectionState = "connecting" | "open" | "lost";

export const CONNECTION_LOST_DETAIL =
  "Connection lost before the answer arrived. Reload the page to see what was saved.";

const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 16000];

export function useAdminAgent() {
  const client = useClient();
  // The admin bearer token is read from localStorage *after* mount (useAuth),
  // so it starts null and becomes available on a later render. Both the history
  // fetch and the socket must (re)run when it arrives — hence they key on
  // `token` (a primitive: immune to the client-object identity churn that a
  // `[client]` dep would cause), not on mount alone.
  const { token } = useAuth();
  const [turns, setTurns] = useState<AdminTurn[]>([]);
  const [isStreaming, setIsStreaming] = useState(false);
  // The panel is ready to take a prompt only when its socket is open AND the
  // saved conversation has loaded (or failed to): a prompt sent earlier either
  // threw "not open" or was wiped when the history landed over it.
  const [connection, setConnection] = useState<AdminAgentConnectionState>("connecting");
  const socketOpen = connection === "open";
  const [historyLoaded, setHistoryLoaded] = useState(false);
  // Prompts sent so far, the count when the screen last matched the saved
  // conversation, and resets so far: a history load never overwrites turns
  // made (or cleared) after it began or since the last load.
  const sendCountRef = useRef(0);
  const loadedSendCountRef = useRef(0);
  const resetCountRef = useRef(0);
  const streamingRef = useRef(false);
  streamingRef.current = isStreaming;
  /** A turn still waiting on its answer when the socket it ran on goes away. */
  const failPendingTurn = useCallback(() => {
    if (!streamingRef.current) return;
    const id = lastTurnIdRef.current;
    if (id) {
      setTurns((prev) =>
        prev.map((t) =>
          t.id === id && t.status === "pending"
            ? {
                ...t,
                status: "error",
                errorDetail: CONNECTION_LOST_DETAIL,
                pendingConfirm: undefined,
              }
            : t
        )
      );
    }
    streamingRef.current = false;
    setIsStreaming(false);
  }, []);
  const lastTurnIdRef = useRef<string | null>(null);
  const bufferRef = useRef("");
  const connectionRef = useRef<AdminAgentConnection | null>(null);
  // Monotonic id for the current socket "generation". Every connect() bumps it;
  // each socket's handlers capture their own connId and no-op once a newer
  // socket has superseded them. Without this, a stale socket's async onClose
  // (StrictMode double-mount, panel remount, or a reconnect race) would run
  // AFTER a newer socket was already stored in connectionRef and null out the
  // LIVE reference — making send() throw "Not connected" over an open socket.
  // Mirrors packages/chat-core/src/useChatEngine.ts (activeConnIdRef).
  const activeConnIdRef = useRef(0);
  // Read `client` through a ref so reconnects use the latest client without the
  // effect depending on its (churn-prone) identity — it keys on `token` instead.
  const clientRef = useRef(client);
  clientRef.current = client;

  useEffect(() => {
    if (!token) return;
    let stale = false;
    const resetsBefore = resetCountRef.current;
    setHistoryLoaded(false);
    clientRef.current.admin
      .getAdminConversation()
      .then((conv) => {
        if (stale) return;
        // A token refresh re-runs this load while the conversation is already
        // on screen. Once anything was sent, such a reload does NOT replace
        // the screen, until a Reset or a page reload: the answer is stored
        // only after `done` is sent, so a reload right after `done` could
        // replace a real answer with "No reply was stored". Before the first
        // send the screen matches the saved conversation, and the replace is
        // safe (and never a prepend, which would show every turn twice). A
        // Reset that ran meanwhile would be undone by this load, so skip too.
        if (sendCountRef.current !== loadedSendCountRef.current) return;
        if (resetCountRef.current !== resetsBefore) return;
        loadedSendCountRef.current = sendCountRef.current;
        setTurns(hydrateTurns(conv.messages));
      })
      .catch(() => {})
      .finally(() => {
        if (!stale) setHistoryLoaded(true);
      });
    return () => {
      stale = true;
    };
    // Re-runs when the token loads/changes; client read via ref so unrelated
    // re-renders don't refetch.
  }, [token]);

  const { executeAll } = useAgentActions();
  const executeAllRef = useRef(executeAll);
  executeAllRef.current = executeAll;

  useEffect(() => {
    // No token yet (still loading from storage) → don't open a token-less socket
    // that the backend would reject; the effect re-runs once the token arrives.
    if (!token) return;
    let destroyed = false;
    let attempts = 0;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    // Reconnect only on transport-level drops, never on application closes
    // (4001 auth, 1000 normal, 1003 version) — hammering those is pointless.
    function shouldReconnect(code: number): boolean {
      return code === 1001 || code === 1006 || code === 1011;
    }

    function connect() {
      if (destroyed) return;
      const connId = ++activeConnIdRef.current;
      const conn = clientRef.current.admin.connectAgent({
        onOpen() {
          if (destroyed || activeConnIdRef.current !== connId) return;
          attempts = 0;
          setConnection("open");
        },
        onClose(event) {
          // Ignore a superseded socket's close entirely — it must NOT touch the
          // live connectionRef (that spurious null was the "Not connected" bug).
          if (destroyed || activeConnIdRef.current !== connId) return;
          failPendingTurn();
          const code = event?.code ?? 1006;
          if (shouldReconnect(code) && attempts < RECONNECT_DELAYS_MS.length) {
            setConnection("connecting");
            const delay = RECONNECT_DELAYS_MS[attempts];
            attempts++;
            reconnectTimer = setTimeout(connect, delay);
          } else {
            // 4001/1000/1003, or the retries are used up: nothing will reopen it.
            setConnection("lost");
          }
        },
        onSocketError() {
          // onClose fires right after in every browser WebSocket implementation;
          // reconnect is handled there so there is nothing further to do here.
        },
        onText(chunk, meta) {
          bufferRef.current += chunk;
          const id = lastTurnIdRef.current;
          if (!id) return;
          const text = bufferRef.current;
          const cutOff = meta?.cutOff === true ? true : undefined;
          const cutOffReason = cutOff ? (meta?.cutOffReason ?? "length") : undefined;
          setTurns((prev) =>
            prev.map((t) => (t.id === id ? { ...t, responseText: text, cutOff, cutOffReason } : t))
          );
        },
        onAction(raw) {
          const action = raw as AgentAction;
          executeAllRef.current([action]);
          const id = lastTurnIdRef.current;
          if (!id) return;
          setTurns((prev) =>
            prev.map((t) => (t.id === id ? { ...t, actions: [...(t.actions ?? []), action] } : t))
          );
        },
        onTraceEvent(event: ApiAgentTraceEvent) {
          const id = lastTurnIdRef.current;
          if (!id) return;
          setTurns((prev) =>
            prev.map((t) => (t.id === id ? { ...t, traceEvents: [...t.traceEvents, event] } : t))
          );
        },
        onFile(file) {
          const id = lastTurnIdRef.current;
          if (!id) return;
          const chip = chipOf(file);
          setTurns((prev) =>
            prev.map((t) => (t.id === id ? { ...t, files: [...(t.files ?? []), chip] } : t))
          );
        },
        onDone() {
          const id = lastTurnIdRef.current;
          if (id) setTurns((prev) => prev.map((t) => (t.id === id ? { ...t, status: "done" } : t)));
          setIsStreaming(false);
        },
        onError(detail) {
          const id = lastTurnIdRef.current;
          if (id) {
            setTurns((prev) =>
              prev.map((t) => (t.id === id ? { ...t, status: "error", errorDetail: detail } : t))
            );
          }
          setIsStreaming(false);
        },
        onConfirmRequest(req) {
          const id = lastTurnIdRef.current;
          if (!id) return;
          setTurns((prev) =>
            prev.map((t) =>
              t.id === id
                ? {
                    ...t,
                    pendingConfirm: {
                      requestId: req.request_id,
                      tool: req.tool,
                      arguments: req.arguments,
                      details: req.details,
                    },
                  }
                : t
            )
          );
        },
      });
      connectionRef.current = conn;
    }

    connect();

    return () => {
      destroyed = true;
      setConnection("connecting");
      failPendingTurn();
      if (reconnectTimer) clearTimeout(reconnectTimer);
      connectionRef.current?.close();
      connectionRef.current = null;
    };
    // Keyed on `token`: connect when it arrives, reconnect on re-auth, tear down
    // on sign-out. Client read via ref so re-renders don't churn the socket.
  }, [token, failPendingTurn]);

  const ready = socketOpen && historyLoaded;
  const readyRef = useRef(ready);
  readyRef.current = ready;

  /** Send a prompt. Returns false, doing nothing, while the panel is not ready. */
  const send = useCallback(
    (
      text: string,
      opts?: { detailed?: boolean; debug?: boolean; files?: AdminFileChip[] }
    ): boolean => {
      if (!readyRef.current) return false;
      sendCountRef.current += 1;
      const turnId = newId();
      lastTurnIdRef.current = turnId;
      bufferRef.current = "";

      const files = opts?.files?.length ? opts.files : undefined;
      setTurns((prev) => [
        ...prev,
        {
          id: turnId,
          userText: text,
          responseText: "",
          status: "pending",
          traceEvents: [],
          userFiles: files,
        },
      ]);
      setIsStreaming(true);

      try {
        if (!connectionRef.current) throw new Error("Not connected");
        connectionRef.current.sendPrompt(text, {
          detailed: opts?.detailed,
          debug: opts?.debug,
          fileIds: files?.map((f) => f.id),
        });
      } catch (err: unknown) {
        const detail = err instanceof Error ? err.message : "Request failed";
        setTurns((prev) =>
          prev.map((t) => (t.id === turnId ? { ...t, status: "error", errorDetail: detail } : t))
        );
        setIsStreaming(false);
      }
      return true;
    },
    []
  );

  /** Save a file of the conversation (one a tool produced, or one sent) to the admin's disk. */
  const downloadFile = useCallback(
    async (chip: AdminFileChip) => {
      const { blob, filename } = await client.admin.downloadAdminAgentFile(chip.id);
      downloadBlob(blob, filename ?? chip.name);
    },
    [client]
  );

  const reset = useCallback(async () => {
    resetCountRef.current += 1;
    await client.admin.resetAdminConversation();
    // Screen and server are both empty now, so they match again.
    loadedSendCountRef.current = sendCountRef.current;
    setTurns([]);
  }, [client]);

  const respondConfirm = useCallback((turnId: string, requestId: string, approved: boolean) => {
    connectionRef.current?.sendConfirmReply(requestId, approved);
    setTurns((prev) =>
      prev.map((t) => (t.id === turnId ? { ...t, pendingConfirm: undefined } : t))
    );
  }, []);

  return { turns, isStreaming, ready, connection, send, reset, respondConfirm, downloadFile };
}
