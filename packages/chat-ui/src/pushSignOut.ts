import type { CollHiveClient } from "@collhive/api-client";
import type { PushDevice } from "@collhive/chat-core";

/** The longest sign-out waits for the server to forget this device. */
const FORGET_TIMEOUT_MS = 3000;

/**
 * Signing out turns this device's notifications off: the server forgets its subscription and the
 * browser drops it, so the next person to sign in on this browser starts from off. Done BEFORE the
 * session ends (the call needs it), best effort and bounded: a failure or a slow server never keeps
 * the employee signed in. A session that already expired cannot do this; that device's row goes
 * when the push service says the subscription is gone, or when someone signs in on it.
 */
export async function forgetThisDevice(
  client: CollHiveClient | null,
  push: PushDevice | undefined
): Promise<void> {
  if (!push || push.support() !== "supported") return;
  const work = (async () => {
    const device = await push.deviceId();
    if (device === null) return;
    try {
      if (client) await client.deletePushSubscription(device);
    } finally {
      // Even when the server could not be told: its row then dies with the subscription (the
      // push service answers 404/410 for it).
      await push.unsubscribe();
    }
  })();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const limit = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, FORGET_TIMEOUT_MS);
  });
  try {
    await Promise.race([work, limit]);
  } catch {
    // Best effort.
  } finally {
    clearTimeout(timer);
  }
}
