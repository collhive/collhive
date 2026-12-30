import { PUSH_PRESENCE_HEARTBEAT_MS, type PushDevice } from "@collhive/chat-core";
import { useEffect, useRef } from "react";

interface Opts {
  /** This device's push subscription; the hook does nothing without one. */
  push: PushDevice | undefined;
  /** The workspace allows notifications. */
  enabled: boolean;
  /** The chat socket is open. */
  socketOpen: boolean;
  /** The conversation the chat shows (null: a new chat). */
  conversationId: string | null;
  /** The conversation is in front: no screen is open over it. */
  onScreen: boolean;
  /** Sends the report over the socket (`sendPresence` of the chat engine). */
  send: (device: string, conversationId: string | null, visible: boolean) => void;
  /** Changes when the device turned notifications on or off, so the report goes out at once. */
  version: number;
}

/**
 * Tells the server, over the chat socket, which conversation this device's page shows and whether
 * the page is visible: when either changes, when the page is shown or hidden, and every minute
 * while it is visible. The server skips a notification for a conversation a device of the employee
 * is looking at. A device with no push subscription reports nothing.
 */
export function usePushPresence({
  push,
  enabled,
  socketOpen,
  conversationId,
  onScreen,
  send,
  version,
}: Opts) {
  const sendRef = useRef(send);
  sendRef.current = send;

  // biome-ignore lint/correctness/useExhaustiveDependencies: `version` only re-runs the effect
  useEffect(() => {
    if (!push || !enabled || !socketOpen) return;
    let cancelled = false;
    const visible = () => onScreen && document.visibilityState !== "hidden";
    async function report() {
      const device = await push?.deviceId();
      if (cancelled || !device) return;
      sendRef.current(device, conversationId, visible());
    }
    void report();
    const onVisibility = () => void report();
    document.addEventListener("visibilitychange", onVisibility);
    const heartbeat = window.setInterval(() => {
      if (visible()) void report();
    }, PUSH_PRESENCE_HEARTBEAT_MS);
    return () => {
      cancelled = true;
      document.removeEventListener("visibilitychange", onVisibility);
      window.clearInterval(heartbeat);
    };
  }, [push, enabled, socketOpen, conversationId, onScreen, version]);
}
