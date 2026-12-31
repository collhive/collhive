import { PUSH_PRESENCE_HEARTBEAT_MS } from "@collhive/chat-core";
import { useEffect, useRef } from "react";

interface Opts {
  /** The workspace allows notifications. */
  enabled: boolean;
  /** The chat socket is open. */
  socketOpen: boolean;
  /** The conversation the chat shows (null: a new chat). */
  conversationId: string | null;
  /** The conversation is in front: no screen is open over it. */
  onScreen: boolean;
  /** Sends the report over the socket (`sendPresence` of the chat engine). */
  send: (conversationId: string | null, visible: boolean) => void;
}

/**
 * Tells the server, over the chat socket, which conversation this window shows and whether it is
 * visible: when either changes, when the page is shown or hidden, and every minute while it is
 * visible. A conversation open (and visible) in any window of the employee - on a device with
 * notifications on or not - silences its notifications on all their devices. Every window
 * reports; the server keeps one row per socket and drops it when the socket closes.
 */
export function usePushPresence({ enabled, socketOpen, conversationId, onScreen, send }: Opts) {
  const sendRef = useRef(send);
  sendRef.current = send;

  useEffect(() => {
    if (!enabled || !socketOpen) return;
    const visible = () => onScreen && document.visibilityState !== "hidden";
    const report = () => sendRef.current(conversationId, visible());
    report();
    document.addEventListener("visibilitychange", report);
    const heartbeat = window.setInterval(() => {
      if (visible()) report();
    }, PUSH_PRESENCE_HEARTBEAT_MS);
    return () => {
      document.removeEventListener("visibilitychange", report);
      window.clearInterval(heartbeat);
    };
  }, [enabled, socketOpen, conversationId, onScreen]);
}
