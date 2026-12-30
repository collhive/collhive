import type { CollHiveClient } from "@collhive/api-client";
import {
  NOTIFICATIONS_BLOCKED,
  NOTIFICATIONS_BOX_HINTS,
  NOTIFICATIONS_BOX_LABELS,
  NOTIFICATIONS_BOXES_LABEL,
  NOTIFICATIONS_INTRO,
  NOTIFICATIONS_NEEDS_INSTALL,
  NOTIFICATIONS_SWITCH_LABEL,
  NOTIFICATIONS_TITLE,
  NOTIFICATIONS_UNSUPPORTED,
  type PushDevice,
} from "@collhive/chat-core";
import { chatButtonStyle } from "../chatControlStyles";
import { type NotificationBox, useNotificationSettings } from "../hooks/useNotificationSettings";
import ConfirmModal from "./ConfirmModal";

interface Props {
  client: CollHiveClient;
  push: PushDevice;
  onClose: () => void;
  /** A switch was turned on or off here (the page then reports its presence at once). */
  onChanged?: () => void;
}

const mutedText = {
  fontSize: 12,
  color: "var(--color-text-secondary)",
  lineHeight: 1.6,
} as const;

const BOXES: NotificationBox[] = ["notify_answers", "notify_waiting", "notify_automations"];

/**
 * The settings menu's "Notifications": this device's switch ("Notify me on this device", which
 * asks the browser's permission) and the three boxes under it (all ticked at first). Where it
 * cannot work, it says why and what to do instead - the browser blocked notifications, the browser
 * has no Web Push, or an iPhone where the app is not on the Home Screen - and offers no switch.
 * Each device has its own switch and boxes.
 */
export default function NotificationsPanel({ client, push, onClose, onChanged }: Props) {
  const { phase, busy, notice, reload, turnOn, turnOff, setBox } = useNotificationSettings(
    client,
    push,
    onChanged
  );
  const on = phase.kind === "on";

  return (
    <ConfirmModal
      title={NOTIFICATIONS_TITLE}
      onCancel={onClose}
      showCloseButton
      maxWidth={480}
      footer={<div />}
    >
      <div data-testid="notifications-panel">
        {phase.kind === "loading" && <div style={mutedText}>Loading…</div>}
        {phase.kind === "unsupported" && (
          <div data-testid="notifications-unsupported" style={mutedText}>
            {NOTIFICATIONS_UNSUPPORTED}
          </div>
        )}
        {phase.kind === "needs_install" && (
          <div data-testid="notifications-needs-install" style={mutedText}>
            {NOTIFICATIONS_NEEDS_INSTALL}
          </div>
        )}
        {phase.kind === "blocked" && (
          <div data-testid="notifications-blocked" style={mutedText}>
            {NOTIFICATIONS_BLOCKED}
          </div>
        )}
        {(phase.kind === "off" || phase.kind === "on") && (
          <>
            <div style={{ ...mutedText, marginBottom: 12 }}>{NOTIFICATIONS_INTRO}</div>
            <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
              <button
                type="button"
                role="switch"
                id="notifications-switch"
                aria-checked={on}
                aria-label={NOTIFICATIONS_SWITCH_LABEL}
                disabled={busy}
                onClick={() => void (on ? turnOff() : turnOn())}
                style={{
                  position: "relative",
                  width: 40,
                  height: 22,
                  flexShrink: 0,
                  padding: 0,
                  border: "1px solid var(--color-border-dark)",
                  borderRadius: 0,
                  background: on
                    ? "var(--color-warm-authority)"
                    : "color-mix(in srgb, var(--color-text-primary) 8%, transparent)",
                  cursor: busy ? "default" : "pointer",
                  opacity: busy ? 0.6 : 1,
                }}
              >
                <span
                  aria-hidden="true"
                  style={{
                    position: "absolute",
                    top: 2,
                    left: on ? 20 : 2,
                    width: 16,
                    height: 16,
                    background: on ? "var(--color-on-accent)" : "var(--color-text-secondary)",
                  }}
                />
              </button>
              <label
                htmlFor="notifications-switch"
                style={{ fontSize: 13, color: "var(--color-text-primary)", cursor: "pointer" }}
              >
                {NOTIFICATIONS_SWITCH_LABEL}
              </label>
            </div>
          </>
        )}
        {phase.kind === "on" && (
          <fieldset
            data-testid="notifications-boxes"
            style={{ border: "none", margin: "16px 0 0", padding: 0, minWidth: 0 }}
          >
            <legend
              style={{
                padding: 0,
                marginBottom: 8,
                fontSize: 10,
                fontWeight: 600,
                letterSpacing: "0.08em",
                textTransform: "uppercase",
                color: "var(--color-text-secondary)",
              }}
            >
              {NOTIFICATIONS_BOXES_LABEL}
            </legend>
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {BOXES.map((box) => (
                <label key={box} style={{ display: "flex", gap: 10, alignItems: "flex-start" }}>
                  <input
                    type="checkbox"
                    checked={phase.settings[box]}
                    disabled={busy}
                    onChange={(e) => void setBox(box, e.target.checked)}
                    style={{ marginTop: 3 }}
                  />
                  <span>
                    <span style={{ fontSize: 13, color: "var(--color-text-primary)" }}>
                      {NOTIFICATIONS_BOX_LABELS[box]}
                    </span>
                    <span style={{ ...mutedText, display: "block" }}>
                      {NOTIFICATIONS_BOX_HINTS[box]}
                    </span>
                  </span>
                </label>
              ))}
            </div>
            {phase.settings.label && (
              <div style={{ ...mutedText, marginTop: 14 }}>This device: {phase.settings.label}</div>
            )}
          </fieldset>
        )}
        {phase.kind === "load_error" && (
          <button
            type="button"
            onClick={() => void reload()}
            style={chatButtonStyle("secondary", { small: true })}
          >
            Try again
          </button>
        )}
        {notice && (
          <div
            role="alert"
            style={{ ...mutedText, marginTop: 12, color: "var(--color-error-on-elevated)" }}
          >
            {notice}
          </div>
        )}
      </div>
    </ConfirmModal>
  );
}
