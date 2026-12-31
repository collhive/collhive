import type { CollHiveClient } from "@collhive/api-client";
import type { PushDevice } from "@collhive/chat-core";

/** The longest sign-out waits for the server to forget this device. */
const FORGET_TIMEOUT_MS = 3000;

/**
 * Signing out turns this device's notifications off: the server forgets its subscription and the
 * browser drops it, so the next person to sign in on this browser starts from off. Done BEFORE the
 * session ends (the call needs it), best effort and bounded: a failure or a slow server never keeps
 * the employee signed in. A session that already expired (or was ended some other way) cannot do this: the
 * browser keeps its subscription and the old employee's row stays on the server, so the next
 * employee's chat load drops it (`useForgetStaleDevice`: the server answers 404 for a device that
 * is not theirs). Until then the old employee's row can still be notified.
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

/**
 * The sign-out sequence: this device's notifications go off first (the call needs the session),
 * and only then does the session end. A failure of the first never stops the second.
 */
export async function signOutForgettingDevice(
  client: CollHiveClient | null,
  push: PushDevice | undefined,
  signOut: () => Promise<void> | void
): Promise<void> {
  await forgetThisDevice(client, push);
  await signOut();
}
