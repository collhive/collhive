"use client";

// Config editor for any block with `subtype === "webhook"` — both
// `trigger/webhook` (inbound, authoring slice) and
// `delivery/webhook` (outbound). Both sides declare the auth METHOD only, in an
// identical auth_type/signature_header shape — no secret lives here; a
// per-automation secret/URL/target is minted later when a user composes an
// automation from the block. Mirrors the backend validators in
// backend/schemas/automations.py (`validate_webhook_config` for trigger,
// `validate_webhook_delivery_config` for delivery) / backend.db.constants.
// WebhookAuthType — but the delivery-side validator is a strict SUBSET of
// the trigger-side one, not an exact mirror: it has no `provider` field.
// This editor still renders the Provider input for both sides (this
// component doesn't know which kind it's editing), but `provider` is
// trigger-only — the outbound send path never reads it off a
// delivery/webhook block's config.

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const selectClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none appearance-none";
const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
  border: "1px solid var(--color-border-dark)",
};
const inputClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export type WebhookAuthType = "token" | "hmac";

export type WebhookConfigValue = {
  authType: WebhookAuthType;
  signatureHeader: string;
  provider: string;
};

export function WebhookConfigFields({
  value,
  onChange,
  error,
}: {
  value: WebhookConfigValue;
  onChange: (value: WebhookConfigValue) => void;
  error?: string | null;
}) {
  return (
    <div className="space-y-3">
      <div>
        <label className={labelClass} style={labelStyle} htmlFor="form-block-webhook-auth-type">
          Auth Type (webhook)
        </label>
        <select
          id="form-block-webhook-auth-type"
          data-agent-id="form-block-webhook-auth-type"
          className={selectClass}
          style={selectStyle}
          value={value.authType}
          onChange={(e) => onChange({ ...value, authType: e.target.value as WebhookAuthType })}
        >
          <option value="token">Token</option>
          <option value="hmac">HMAC</option>
        </select>
        <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Declares the auth method only. The per-automation URL and secret are minted when a user
          composes an automation from this block (not yet built — a following runtime slice).
        </p>
      </div>

      {value.authType === "hmac" && (
        <>
          <div>
            <label
              className={labelClass}
              style={labelStyle}
              htmlFor="form-block-webhook-signature-header"
            >
              Signature Header
            </label>
            <input
              id="form-block-webhook-signature-header"
              data-agent-id="form-block-webhook-signature-header"
              className={inputClass}
              style={inputStyle}
              value={value.signatureHeader}
              onChange={(e) => onChange({ ...value, signatureHeader: e.target.value })}
              placeholder="X-Hub-Signature-256"
            />
          </div>
          <div>
            <label className={labelClass} style={labelStyle} htmlFor="form-block-webhook-provider">
              Provider (optional)
            </label>
            <input
              id="form-block-webhook-provider"
              data-agent-id="form-block-webhook-provider"
              className={inputClass}
              style={inputStyle}
              value={value.provider}
              onChange={(e) => onChange({ ...value, provider: e.target.value })}
              placeholder="github"
            />
          </div>
        </>
      )}

      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
