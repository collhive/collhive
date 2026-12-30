import type { CollHiveClient } from "@collhive/api-client";
import type { PushDevice } from "@collhive/chat-core";
import { useEffect } from "react";

/**
 * When the chat loads on a browser that still holds a push subscription which the server does not
 * know for THIS employee (404: the earlier person's session ended without signing out - it
 * expired, or was revoked), the subscription is dropped from the browser. Their row on the server
 * then dies with it on the push service's next 410, so the new employee's browser never carries
 * the previous person's notifications. Any other answer (a network error, a 5xx) changes nothing.
 */
export function useForgetStaleDevice(client: CollHiveClient | null, push: PushDevice | undefined) {
  useEffect(() => {
    if (!client || !push || push.support() !== "supported") return;
    let cancelled = false;
    void (async () => {
      try {
        const device = await push.deviceId();
        if (cancelled || device === null) return;
        try {
          await client.getPushSettings(device);
        } catch (e) {
          if ((e as { status?: number } | null)?.status === 404 && !cancelled) {
            await push.unsubscribe();
          }
        }
      } catch {
        // Best effort.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, push]);
}
