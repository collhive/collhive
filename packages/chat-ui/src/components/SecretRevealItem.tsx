import type { TurnSecret } from "@collhive/chat-core";
import {
  copyText,
  SECRET_COPIED_ANNOUNCEMENT,
  SECRET_COPIED_LABEL,
  SECRET_COPY_LABEL,
  SECRET_DISMISS_CANCEL_LABEL,
  SECRET_DISMISS_CONFIRM_LABEL,
  SECRET_DISMISS_CONFIRM_TEXT,
  SECRET_DISMISS_LABEL,
  SECRET_DISMISSED_ANNOUNCEMENT,
  SECRET_HIDE_LABEL,
  SECRET_LOAD_FAILED_TEXT,
  SECRET_MASK,
  SECRET_REVEAL_LABEL,
  SECRET_REVEALED_ANNOUNCEMENT,
} from "@collhive/chat-core";
import { type CSSProperties, useEffect, useRef, useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";

interface Props {
  secret: TurnSecret;
  /** Fetches the value from the owner-only route; rejects once it is gone. */
  onReveal: (secretId: string) => Promise<string>;
  /** Drops the secret for good. */
  onDismiss: (secretId: string) => Promise<void>;
}

const visuallyHiddenStyle: CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  margin: -1,
  padding: 0,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

/**
 * One secret of the reveal box: its label, the value masked, and
 * Reveal / Copy / Dismiss. The value is fetched on demand and held in this component's
 * state only while it is on screen (Hide, or a failed load, drops it): it is never in a
 * turn, a frame or the cache. While masked the value is not in the DOM at all, so a screen
 * reader cannot speak it; the mask is hidden from it and the row's name says "hidden".
 * Dismiss asks first (inline, so the keyboard and screen reader stay in the page).
 */
export default function SecretRevealItem({ secret, onReveal, onDismiss }: Props) {
  const [value, setValue] = useState<string | null>(null);
  const [busy, setBusy] = useState<"reveal" | "copy" | "dismiss" | null>(null);
  const [error, setError] = useState(false);
  const [copied, setCopied] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const confirmRef = useRef<HTMLButtonElement>(null);
  const copiedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (copiedTimer.current) clearTimeout(copiedTimer.current);
    },
    []
  );
  useEffect(() => {
    if (confirming) confirmRef.current?.focus();
  }, [confirming]);

  async function toggleReveal() {
    if (value !== null) {
      setValue(null);
      return;
    }
    if (busy) return;
    setBusy("reveal");
    setError(false);
    try {
      setValue(await onReveal(secret.id));
      setAnnouncement(SECRET_REVEALED_ANNOUNCEMENT);
    } catch {
      setError(true);
    } finally {
      setBusy(null);
    }
  }

  async function copy() {
    if (busy) return;
    setBusy("copy");
    setError(false);
    try {
      // Copying does not show the value: it is fetched, copied and dropped.
      const text = value ?? (await onReveal(secret.id));
      if (await copyText(text)) {
        setCopied(true);
        setAnnouncement(SECRET_COPIED_ANNOUNCEMENT);
        if (copiedTimer.current) clearTimeout(copiedTimer.current);
        copiedTimer.current = setTimeout(() => setCopied(false), 2000);
      } else {
        setError(true);
      }
    } catch {
      setError(true);
    } finally {
      setBusy(null);
    }
  }

  async function dismiss() {
    if (busy) return;
    setBusy("dismiss");
    setError(false);
    try {
      await onDismiss(secret.id);
      setValue(null);
      setAnnouncement(SECRET_DISMISSED_ANNOUNCEMENT);
    } catch {
      setError(true);
      setConfirming(false);
    } finally {
      setBusy(null);
    }
  }

  const details = [
    secret.url ? `URL: ${secret.url}` : null,
    secret.authMode ? `Authentication: ${secret.authMode}` : null,
    secret.signatureHeader ? `Signature header: ${secret.signatureHeader}` : null,
  ].filter((d): d is string => d !== null);

  return (
    <div data-testid="secret-reveal-item" style={{ marginTop: 8 }}>
      <span role="status" aria-live="polite" style={visuallyHiddenStyle}>
        {announcement}
      </span>
      <div style={{ fontWeight: 600, overflowWrap: "anywhere" }}>{secret.label}</div>
      {details.map((d) => (
        <div
          key={d}
          style={{ fontSize: 12, color: "var(--color-text-secondary)", overflowWrap: "anywhere" }}
        >
          {d}
        </div>
      ))}
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 8,
          marginTop: 4,
        }}
      >
        {value === null ? (
          <span
            data-testid="secret-value-masked"
            role="img"
            aria-label={`${secret.label}: hidden. Use ${SECRET_REVEAL_LABEL} to show it.`}
            style={{ fontFamily: "monospace", letterSpacing: 1 }}
          >
            {SECRET_MASK}
          </span>
        ) : (
          <code
            data-testid="secret-value"
            // biome-ignore lint/a11y/noNoninteractiveTabindex: lets the keyboard reach and select the value
            tabIndex={0}
            style={{
              fontFamily: "monospace",
              userSelect: "all",
              overflowWrap: "anywhere",
              padding: "2px 6px",
              border: "1px solid var(--color-border-dark)",
            }}
          >
            {value}
          </code>
        )}
        <button
          type="button"
          onClick={() => void toggleReveal()}
          disabled={busy !== null}
          aria-pressed={value !== null}
          aria-label={`${value === null ? SECRET_REVEAL_LABEL : SECRET_HIDE_LABEL} ${secret.label}`}
          style={chatButtonStyle("ghost", { small: true, disabled: busy !== null })}
        >
          {value === null ? SECRET_REVEAL_LABEL : SECRET_HIDE_LABEL}
        </button>
        <button
          type="button"
          onClick={() => void copy()}
          disabled={busy !== null}
          aria-label={`${SECRET_COPY_LABEL} ${secret.label}`}
          style={chatButtonStyle("ghost", { small: true, disabled: busy !== null })}
        >
          {copied ? SECRET_COPIED_LABEL : SECRET_COPY_LABEL}
        </button>
        <button
          type="button"
          onClick={() => setConfirming(true)}
          disabled={busy !== null || confirming}
          aria-label={`${SECRET_DISMISS_LABEL} ${secret.label}`}
          style={chatButtonStyle("ghost", { small: true, disabled: busy !== null || confirming })}
        >
          {SECRET_DISMISS_LABEL}
        </button>
      </div>
      {confirming && (
        <fieldset
          data-testid="secret-dismiss-confirm"
          style={{
            margin: "6px 0 0",
            minWidth: 0,
            padding: "6px 10px",
            border: "1px solid var(--color-border-accent)",
            fontSize: 12,
          }}
        >
          <legend style={visuallyHiddenStyle}>{`${SECRET_DISMISS_LABEL} ${secret.label}`}</legend>
          <div>{SECRET_DISMISS_CONFIRM_TEXT}</div>
          <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
            <button
              ref={confirmRef}
              type="button"
              onClick={() => void dismiss()}
              disabled={busy !== null}
              style={chatButtonStyle("danger", { small: true, disabled: busy !== null })}
            >
              {SECRET_DISMISS_CONFIRM_LABEL}
            </button>
            <button
              type="button"
              onClick={() => setConfirming(false)}
              disabled={busy !== null}
              style={chatButtonStyle("ghost", { small: true, disabled: busy !== null })}
            >
              {SECRET_DISMISS_CANCEL_LABEL}
            </button>
          </div>
        </fieldset>
      )}
      {error && (
        <div role="alert" style={{ marginTop: 4, fontSize: 12, color: "var(--color-error)" }}>
          {SECRET_LOAD_FAILED_TEXT}
        </div>
      )}
    </div>
  );
}
