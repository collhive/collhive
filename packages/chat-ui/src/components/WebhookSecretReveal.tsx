import CopyButton from "./CopyButton";

interface Props {
  webhookUrl: string;
  webhookSecret: string;
  /**
   * 'token' | 'hmac' — which instruction copy to show below the secret
   * (HMAC slice). Defaults to 'token' when omitted/null so a
   * response that predates this field (shouldn't happen post-rollout, but
   * cheap to guard) still renders sensible copy.
   */
  webhookAuthType?: string | null;
  /**
   * Only meaningful when webhookAuthType === 'hmac' — the header name the
   * caller's provider must send the HMAC-SHA256 signature in (e.g.
   * "X-Hub-Signature-256").
   */
  webhookSignatureHeader?: string | null;
  /**
   * 'inbound' (default) is the original trigger-webhook reveal —
   * a CollHive-hosted URL the CALLER's sender POSTs to, byte-for-byte
   * unchanged. 'outbound' is the delivery-webhook reveal —
   * `webhookUrl` here is the USER-SUPPLIED delivery target URL (informational
   * — CollHive doesn't host it), and the instruction copy flips direction:
   * CollHive is the sender, the user's receiver must verify.
   */
  direction?: "inbound" | "outbound";
  onDone: () => void;
}

const labelStyle: React.CSSProperties = {
  fontSize: 11,
  fontFamily: "var(--font-mono)",
  letterSpacing: "0.04em",
  color: "var(--color-text-secondary)",
  marginBottom: 4,
  display: "block",
};

const valueRowStyle: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
  borderRadius: 0,
  padding: "7px 10px",
  fontSize: 12,
  fontFamily: "var(--font-mono)",
  color: "var(--color-text-primary)",
  wordBreak: "break-all",
};

/**
 * Shown once, immediately after creating an automation that mints a webhook
 * secret — either an INBOUND trigger webhook (`direction="inbound"`, the default) or an OUTBOUND delivery webhook (`direction="outbound"`). The backend returns the plaintext
 * secret exactly once on the create response — only a derived form (hash, or
 * the encrypted form for outbound) is persisted server-side, so there is no
 * "reveal again" path. This panel exists to make that unmistakable to the
 * user before they navigate away.
 */
export default function WebhookSecretReveal({
  webhookUrl,
  webhookSecret,
  webhookAuthType,
  webhookSignatureHeader,
  direction = "inbound",
  onDone,
}: Props) {
  const isHmac = webhookAuthType === "hmac";
  const isOutbound = direction === "outbound";

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div
        role="alert"
        style={{
          background: "color-mix(in srgb, var(--color-attention) 12%, transparent)",
          border: "1px solid var(--color-attention)",
          borderRadius: 0,
          padding: "10px 12px",
          fontSize: 12,
          color: "var(--color-attention)",
          lineHeight: 1.5,
        }}
      >
        This secret is shown <strong>only once</strong> and cannot be retrieved again. Copy it now —
        if you lose it, you'll need to delete this automation and create a new one.
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <label htmlFor="webhook-url" style={labelStyle}>
          {isOutbound ? "Delivery target URL" : "Webhook URL"}
        </label>
        <div style={valueRowStyle}>
          <span id="webhook-url">{webhookUrl}</span>
          <CopyButton
            getText={() => webhookUrl}
            title={isOutbound ? "Copy delivery target URL" : "Copy webhook URL"}
          />
        </div>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <label htmlFor="webhook-secret" style={labelStyle}>
          Webhook Secret
        </label>
        <div style={valueRowStyle}>
          <span id="webhook-secret">{webhookSecret}</span>
          <CopyButton getText={() => webhookSecret} title="Copy webhook secret" />
        </div>
      </div>

      <div
        style={{
          fontSize: 11,
          color: "var(--color-text-secondary)",
          fontFamily: "var(--font-mono)",
          lineHeight: 1.6,
        }}
      >
        {isOutbound ? (
          <>
            CollHive will POST each result to this URL, signed with the secret below. Configure your
            receiver to verify it.{" "}
            {isHmac ? (
              <>
                CollHive signs each request body with <strong>HMAC-SHA256</strong> and sends the
                signature in the <code>{webhookSignatureHeader || "configured"}</code> header (a{" "}
                <code>sha256=</code> prefix); verify it with this secret.
              </>
            ) : (
              <>
                CollHive sends the secret in the <code>X-Webhook-Secret</code> header.
              </>
            )}
          </>
        ) : isHmac ? (
          <>
            Configure this secret in your webhook provider. It must sign each request body with{" "}
            <strong>HMAC-SHA256</strong> and send the hex signature in the{" "}
            <code>{webhookSignatureHeader || "configured"}</code> header (a <code>sha256=</code>{" "}
            prefix is accepted).
          </>
        ) : (
          <>
            Send the secret in the <code>X-Webhook-Secret</code> header on every request to the URL
            above.
          </>
        )}
      </div>

      <div style={{ display: "flex", justifyContent: "flex-end", marginTop: 4 }}>
        <button
          type="button"
          onClick={onDone}
          style={{
            background: "var(--color-warm-authority)",
            border: "none",
            borderRadius: 0,
            padding: "6px 14px",
            fontSize: 12,
            color: "var(--color-on-accent)",
            cursor: "pointer",
          }}
        >
          Done
        </button>
      </div>
    </div>
  );
}
