import { useEffect, useRef } from "react";

/** The message the service worker posts to an open chat when a notification is tapped. */
export const OPEN_CONVERSATION_MESSAGE = "collhive:open-conversation";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The conversation id a notification asks to open: `?conversation=<id>` of the page's own URL. */
export function conversationFromSearch(search: string): string | null {
  const value = new URLSearchParams(search).get("conversation");
  return value !== null && UUID.test(value) ? value.toLowerCase() : null;
}

/**
 * Opens the conversation a tapped notification names: the page was opened on
 * `/?conversation=<id>` (the id is taken out of the address so a reload does not reopen it), or an
 * already open page is told by the service worker. *open* gets the id; it is called through a ref, so
 * its identity does not matter.
 */
export function useOpenConversationRequests(open: (conversationId: string) => void) {
  const openRef = useRef(open);
  openRef.current = open;

  useEffect(() => {
    const fromUrl = conversationFromSearch(window.location.search);
    if (fromUrl !== null) {
      const url = new URL(window.location.href);
      url.searchParams.delete("conversation");
      window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
      openRef.current(fromUrl);
    }
    const container = typeof navigator !== "undefined" ? navigator.serviceWorker : undefined;
    if (!container) return;
    function onMessage(event: MessageEvent) {
      const data = event.data as { type?: unknown; conversationId?: unknown } | null;
      if (data?.type !== OPEN_CONVERSATION_MESSAGE || typeof data.conversationId !== "string") {
        return;
      }
      if (UUID.test(data.conversationId)) openRef.current(data.conversationId.toLowerCase());
    }
    container.addEventListener("message", onMessage);
    return () => container.removeEventListener("message", onMessage);
  }, []);
}
