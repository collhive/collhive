import type { WebhookCredentialOut } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { apiErrorMessage } from "../apiError";
import ConfirmModal from "./ConfirmModal";
import CopyButton from "./CopyButton";
import WebhookSecretReveal from "./WebhookSecretReveal";

interface Props {
  webhooks: WebhookCredentialOut[];
  /**
   * Rotates ONE credential's secret, identified by its `rotate_token`
   * (always non-null: `step_id` when the row has
   * one, else the row's own internal id; see `WebhookCredentialOut.
   * rotate_token`'s own docstring). Sending this value back makes the
   * backend's ambiguous-rotate 409 unreachable from this component —
   * every row's token is already unambiguous on its own.
   *
   * Resolves with the FULL current `webhooks` list off the rotate
   * response (secret populated only on the entry this call just
   * rotated) — this component reveals that entry's secret itself, once,
   * and never stores it beyond that: the caller is expected to persist
   * only a secret-stripped copy of the response in longer-lived state.
   */
  onRotate: (rotateToken: string) => Promise<WebhookCredentialOut[]>;
}

/** A row's stable React/lookup key — always `rotate_token` (always
 * non-null, unlike `step_id`, which is `null` for a legacy row). */
function rowKey(webhook: Pick<WebhookCredentialOut, "rotate_token">): string {
  return webhook.rotate_token;
}

interface RevealedRotation {
  url: string;
  secret: string;
  authMode: string;
  signatureHeader: string | null;
}

/**
 * The instance-detail "Webhook credentials" section — one row per `AutomationOut.webhooks` entry (a
 * graph may
 * declare more than one `trigger/webhook` step, each with its own
 * independently-rotatable credential; see that field's own docstring),
 * with a per-row Rotate action. Shared by both hosts of
 * `AutomationInstanceScreen` (a shared blueprint's instance AND a
 * private automation) since both read/rotate through this same
 * `webhooks[]` shape — only the bound `onRotate` callback differs
 * (`rotateInstanceWebhookSecret` vs. `rotateWebhookSecret`).
 *
 * The rotated secret is shown exactly once, via the SAME
 * `WebhookSecretReveal` panel the private single-credential list-row UI
 * uses (`AutomationsScreen.tsx`) — never written into this component's
 * `webhooks` prop (this component never reads `.secret` off that prop at
 * all — only off `onRotate`'s own resolved value), never persisted
 * client-side beyond this component's own local `revealedByKey` state.
 *
 * **Per-row reveal:** `revealedByKey` is a MAP, keyed by row — not a
 * single slot — specifically so rotating row B while row A's one-time
 * reveal is still on screen can NEVER clobber A's. A single shared slot
 * (the pre-fix shape) lost A's plaintext forever the instant B's rotate
 * resolved, with no warning: A's old secret is already dead server-side
 * (hard cutover) and its plaintext is not retrievable again. Each row's
 * reveal is independent and stays up until THAT row's own "Done".
 *
 * **Rotate confirm:** the per-row rotate confirm is built on
 * the shared `ConfirmModal` primitive (custom-footer mode, to keep the
 * exact same `data-testid`s the e2e suite and `AutomationInstanceScreen`'s
 * own tests already assert on) — replacing the hand-rolled
 * `role="alertdialog"` shape that stood in before the shared
 * modal merged. `ConfirmModal`'s own focus-restore
 * already returns focus to whichever row's Rotate button opened it (that
 * button stays mounted underneath the modal now, unlike the old inline
 * row-swap), so the bespoke `pendingFocusKey`/ref-based restore this
 * component used to need for the confirm step is gone; it's kept only for
 * the reveal panel's own Done button below, which is not a `ConfirmModal`.
 */
export default function WebhookCredentialsSection({ webhooks, onRotate }: Props) {
  const [confirmingKey, setConfirmingKey] = useState<string | null>(null);
  const [errorByKey, setErrorByKey] = useState<Record<string, string>>({});
  const [revealedByKey, setRevealedByKey] = useState<Record<string, RevealedRotation>>({});

  // Focus follows the row through its
  // normal -> reveal -> normal transitions, since the reveal state
  // replaces that row's DOM subtree wholesale (a fresh set of
  // interactive elements, not a toggled attribute) — without this, focus
  // silently drops to <body> every time. `rotateButtonRefs` remembers
  // each row's own trigger so it can be refocused when the reveal
  // closes; `revealHeadingRefs` is where focus lands when it opens. (The
  // confirm step no longer needs an entry here — see this file's own
  // header comment — `ConfirmModal` restores focus to the still-mounted
  // Rotate button on its own.)
  const rotateButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const revealHeadingRefs = useRef<Record<string, HTMLElement | null>>({});

  const revealedKeys = Object.keys(revealedByKey);
  const lastRevealedKey = revealedKeys[revealedKeys.length - 1];
  useEffect(() => {
    if (lastRevealedKey) revealHeadingRefs.current[lastRevealedKey]?.focus();
    // Only when a NEW reveal appears — re-running on every render would
    // steal focus back from wherever the user has since moved it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastRevealedKey]);

  // Focus must move to the row's OWN Rotate button
  // once its reveal state actually CLOSES — that happens after the click
  // handler that requests the close has already returned (React 18
  // batches the state update). Calling `.focus()` synchronously inside
  // that handler would race the commit and silently drop focus to
  // <body>; queuing the KEY here and focusing it from an effect (which
  // runs post-commit) does not.
  const [pendingFocusKey, setPendingFocusKey] = useState<string | null>(null);
  useEffect(() => {
    if (pendingFocusKey) {
      rotateButtonRefs.current[pendingFocusKey]?.focus();
      setPendingFocusKey(null);
    }
  }, [pendingFocusKey]);

  async function handleConfirmRotate(webhook: WebhookCredentialOut) {
    const key = rowKey(webhook);
    // Leaves the confirm step immediately, win or lose — a failure (e.g.
    // the ambiguous-rotate 409, unreachable via rotate_token in practice
    // but still handled defensively) renders as an error banner on the
    // NORMAL row view below, not by lingering on the confirm dialog.
    setConfirmingKey(null);
    setErrorByKey((prev) => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    try {
      const fresh = await onRotate(webhook.rotate_token);
      const rotated = fresh.find((w) => w.secret != null);
      if (rotated) {
        setRevealedByKey((prev) => ({
          ...prev,
          [rowKey(rotated)]: {
            url: rotated.url,
            secret: rotated.secret as string,
            authMode: rotated.auth_mode,
            signatureHeader: rotated.signature_header ?? null,
          },
        }));
      }
    } catch (e) {
      setErrorByKey((prev) => ({
        ...prev,
        [key]: apiErrorMessage(e, "Failed to rotate this webhook secret."),
      }));
    }
  }

  function dismissReveal(key: string) {
    setRevealedByKey((prev) => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setPendingFocusKey(key);
  }

  return (
    <div>
      <div
        style={{
          fontSize: 10,
          letterSpacing: "0.08em",
          color: "var(--color-text-secondary)",
          textTransform: "uppercase",
          marginBottom: 8,
        }}
      >
        Webhook credentials
      </div>
      {webhooks.length === 0 ? (
        <div style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>
          No webhook trigger on this automation.
        </div>
      ) : (
        <div
          data-testid="webhook-credentials"
          style={{
            border: "1px solid var(--color-border-dark)",
            borderRadius: 0,
            overflow: "hidden",
          }}
        >
          {webhooks.map((webhook, index) => {
            const key = rowKey(webhook);
            const isLast = index === webhooks.length - 1;
            const rowStyle: React.CSSProperties = {
              padding: "10px 14px",
              borderBottom: isLast ? undefined : "1px solid var(--color-border-dark)",
            };
            const revealed = revealedByKey[key];

            if (revealed) {
              return (
                <div key={key} style={rowStyle}>
                  <section
                    ref={(el) => {
                      revealHeadingRefs.current[key] = el;
                    }}
                    tabIndex={-1}
                    aria-label={`New secret for ${webhook.step_name}`}
                  >
                    <WebhookSecretReveal
                      webhookUrl={revealed.url}
                      webhookSecret={revealed.secret}
                      webhookAuthType={revealed.authMode}
                      webhookSignatureHeader={revealed.signatureHeader}
                      onDone={() => dismissReveal(key)}
                    />
                  </section>
                </div>
              );
            }

            return (
              <div key={key} style={rowStyle}>
                <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  <span
                    style={{
                      fontSize: 12,
                      color: "var(--color-text-primary)",
                      flexShrink: 0,
                      minWidth: 110,
                    }}
                  >
                    {webhook.step_name}
                  </span>
                  <span
                    style={{
                      flex: 1,
                      minWidth: 0,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                      fontSize: 11,
                      fontFamily: "var(--font-mono)",
                      color: "var(--color-text-secondary)",
                    }}
                    title={webhook.url}
                  >
                    {webhook.url}
                  </span>
                  <CopyButton
                    getText={() => webhook.url}
                    title={`Copy URL for ${webhook.step_name}`}
                  />
                  <span
                    style={{
                      fontSize: 10,
                      fontFamily: "var(--font-mono)",
                      letterSpacing: "0.04em",
                      color: "var(--color-text-secondary)",
                      textTransform: "uppercase",
                      flexShrink: 0,
                    }}
                  >
                    {webhook.auth_mode}
                    {webhook.auth_mode === "hmac" && webhook.signature_header
                      ? ` · ${webhook.signature_header}`
                      : ""}
                  </span>
                  <button
                    type="button"
                    data-testid={`webhook-rotate-${key}`}
                    aria-label={`Rotate webhook for ${webhook.step_name}`}
                    ref={(el) => {
                      rotateButtonRefs.current[key] = el;
                    }}
                    onClick={() => setConfirmingKey(key)}
                    style={secondaryButtonStyle()}
                  >
                    Rotate
                  </button>
                </div>
                {errorByKey[key] && (
                  <div
                    role="alert"
                    style={{ marginTop: 6, fontSize: 11, color: "var(--color-error)" }}
                  >
                    {errorByKey[key]}
                  </div>
                )}
                {confirmingKey === key && (
                  <ConfirmModal
                    title={`Rotate secret for ${webhook.step_name}?`}
                    description="The current secret stops working immediately."
                    onCancel={() => setConfirmingKey(null)}
                    maxWidth={384}
                    footer={
                      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
                        <button
                          type="button"
                          onClick={() => setConfirmingKey(null)}
                          style={secondaryButtonStyle()}
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          data-testid={`webhook-rotate-confirm-${key}`}
                          onClick={() => void handleConfirmRotate(webhook)}
                          style={secondaryButtonStyle("var(--color-attention)")}
                        >
                          Rotate secret
                        </button>
                      </div>
                    }
                  />
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function secondaryButtonStyle(color = "var(--color-text-secondary)"): React.CSSProperties {
  return {
    fontSize: 11,
    color,
    border: "1px solid var(--color-border-dark)",
    borderRadius: 0,
    padding: "4px 10px",
    background: "none",
    cursor: "pointer",
    flexShrink: 0,
  };
}
