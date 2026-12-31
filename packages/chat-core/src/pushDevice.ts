/**
 * Phone and desktop notifications, the platform's half: this device's browser push subscription.
 * The web adapter implements `PushDevice` over the Push API; a platform with no Web Push (the parked
 * desktop and mobile apps) leaves `PlatformAdapter.push` out, and the chat then shows no
 * Notifications item. The server's half (the devices, their boxes) is the api-client's
 * `/api/push` calls.
 */

/** Why a browser cannot do Web Push, or `supported`: `needs_install` is an iPhone or iPad where
 * the chat is not on the Home Screen (iOS 16.4+ delivers Web Push only to an installed app). */
export type PushSupport = "supported" | "unsupported" | "needs_install";

/** A browser's push subscription, flattened, with a readable label taken once from the browser. */
export interface PushSubscriptionData {
  endpoint: string;
  p256dh: string;
  auth: string;
  label: string | null;
}

export interface PushDevice {
  support(): PushSupport;
  permission(): NotificationPermission;
  requestPermission(): Promise<NotificationPermission>;
  /** This device's id (the SHA-256, hex, of its push endpoint) when its browser holds a
   * subscription, else null. The server addresses a device by it and never sees it in a URL as
   * the endpoint. */
  deviceId(): Promise<string | null>;
  /** Subscribe this browser with the install's public key (replacing a stale subscription). */
  subscribe(publicKey: string): Promise<PushSubscriptionData>;
  /** Drop this browser's subscription. */
  unsubscribe(): Promise<void>;
}

/** The chat repeats its presence report this often while the window is visible (the server stops
 * counting a report after a little over twice this long). */
export const PUSH_PRESENCE_HEARTBEAT_MS = 60_000;

export const NOTIFICATIONS_TITLE = "Notifications";
export const NOTIFICATIONS_SWITCH_LABEL = "Notify me on this device";
export const NOTIFICATIONS_INTRO =
  "Get a notification on this device when CollHive needs you and the chat isn't in front of you. It says who and which conversation, never what was written.";
export const NOTIFICATIONS_BOXES_LABEL = "Tell me when";
export const NOTIFICATIONS_BOX_LABELS = {
  notify_answers: "Answers ready",
  notify_waiting: "Waiting for me",
  notify_automations: "Automations",
} as const;
export const NOTIFICATIONS_BOX_HINTS = {
  notify_answers: "An answer finished, or could not be completed.",
  notify_waiting: "A tool needs your approval, or a question needs your answer.",
  notify_automations: "An automation delivered, or failed.",
} as const;
export const NOTIFICATIONS_UNSUPPORTED =
  "This browser can't receive notifications from CollHive. Try a current Chrome, Edge, Firefox or Safari, or open the chat on your phone's Home Screen.";
export const NOTIFICATIONS_NEEDS_INSTALL =
  "On an iPhone or iPad, notifications work once CollHive is on your Home Screen. Tap Share, then Add to Home Screen, and open it from there.";
export const NOTIFICATIONS_BLOCKED =
  "Notifications are blocked for CollHive in this browser. Allow them in the browser's site settings, then open this panel again.";
export const NOTIFICATIONS_NOT_GRANTED =
  "Notifications weren't allowed, so nothing was turned on. You can try again.";
export const NOTIFICATIONS_WORKSPACE_OFF = "Your workspace has turned notifications off.";
export const NOTIFICATIONS_LOAD_ERROR = "Could not load your notification settings.";
export const NOTIFICATIONS_SAVE_ERROR = "Could not save. Try again.";
export const NOTIFICATIONS_TURN_ON_ERROR = "Could not turn notifications on. Try again.";
export const NOTIFICATIONS_TURN_OFF_ERROR = "Could not turn notifications off. Try again.";
