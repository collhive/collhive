import type { CollHiveClient } from "@collhive/api-client";
import {
  NOTIFICATIONS_LOAD_ERROR,
  NOTIFICATIONS_NOT_GRANTED,
  NOTIFICATIONS_SAVE_ERROR,
  NOTIFICATIONS_TURN_OFF_ERROR,
  NOTIFICATIONS_TURN_ON_ERROR,
  NOTIFICATIONS_WORKSPACE_OFF,
  type PushDevice,
} from "@collhive/chat-core";
import type { PushSettingsOut } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { apiErrorMessage } from "../apiError";

export type NotificationBox = "notify_answers" | "notify_waiting" | "notify_automations";

/** What the Notifications panel shows. `unsupported`, `needs_install` and `blocked` have no switch
 * (it could not work): the panel says why and what to do instead. */
export type NotificationsPhase =
  | { kind: "loading" }
  | { kind: "unsupported" }
  | { kind: "needs_install" }
  | { kind: "blocked" }
  | { kind: "off" }
  | { kind: "on"; settings: PushSettingsOut }
  | { kind: "load_error" };

function isNotFound(error: unknown): boolean {
  return (
    typeof error === "object" && error !== null && (error as { status?: number }).status === 404
  );
}

/**
 * This device's notification settings: what the browser can do, and what the server keeps for
 * this device (its row, found by the hash of the browser's own subscription). Turning on asks the
 * browser's permission, subscribes with the install's key and registers the subscription; turning
 * off removes both. `onChanged` runs after a switch so the page reports where it is looking at once.
 */
export function useNotificationSettings(
  client: CollHiveClient,
  push: PushDevice,
  onChanged?: () => void
) {
  const [phase, setPhase] = useState<NotificationsPhase>({ kind: "loading" });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    const support = push.support();
    if (support !== "supported") {
      setPhase({ kind: support });
      return;
    }
    if (push.permission() === "denied") {
      setPhase({ kind: "blocked" });
      return;
    }
    try {
      const device = push.permission() === "granted" ? await push.deviceId() : null;
      if (device === null) {
        setPhase({ kind: "off" });
        return;
      }
      setPhase({ kind: "on", settings: await client.getPushSettings(device) });
    } catch (e) {
      if (isNotFound(e)) {
        setPhase({ kind: "off" });
        return;
      }
      setNotice(apiErrorMessage(e, NOTIFICATIONS_LOAD_ERROR));
      setPhase({ kind: "load_error" });
    }
  }, [client, push]);

  useEffect(() => {
    void load();
  }, [load]);

  async function turnOn() {
    setBusy(true);
    setNotice(null);
    try {
      let permission = push.permission();
      if (permission === "default") permission = await push.requestPermission();
      if (permission === "denied") {
        setPhase({ kind: "blocked" });
        return;
      }
      if (permission !== "granted") {
        setNotice(NOTIFICATIONS_NOT_GRANTED);
        return;
      }
      const config = await client.getPushConfig();
      if (!config.enabled) {
        setNotice(NOTIFICATIONS_WORKSPACE_OFF);
        return;
      }
      const subscription = await push.subscribe(config.public_key);
      const settings = await client.subscribePush(subscription);
      setPhase({ kind: "on", settings });
      onChanged?.();
    } catch (e) {
      setNotice(apiErrorMessage(e, NOTIFICATIONS_TURN_ON_ERROR));
    } finally {
      setBusy(false);
    }
  }

  async function turnOff() {
    setBusy(true);
    setNotice(null);
    try {
      const device = await push.deviceId();
      if (device !== null) await client.deletePushSubscription(device);
      await push.unsubscribe();
      setPhase({ kind: "off" });
      onChanged?.();
    } catch (e) {
      setNotice(apiErrorMessage(e, NOTIFICATIONS_TURN_OFF_ERROR));
    } finally {
      setBusy(false);
    }
  }

  async function setBox(box: NotificationBox, value: boolean) {
    if (phase.kind !== "on") return;
    setBusy(true);
    setNotice(null);
    try {
      const settings = await client.updatePushSettings(phase.settings.endpoint_hash, {
        [box]: value,
      });
      setPhase({ kind: "on", settings });
    } catch (e) {
      setNotice(apiErrorMessage(e, NOTIFICATIONS_SAVE_ERROR));
    } finally {
      setBusy(false);
    }
  }

  return { phase, busy, notice, reload: load, turnOn, turnOff, setBox };
}
