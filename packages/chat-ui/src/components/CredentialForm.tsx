/**
 * CredentialForm — the per-user static-credential counterpart to
 * InlineConsentMessage. Rendered in place of the OAuth
 * redirect when a tool call on a `credential_scope=per_user` MCP server
 * signals `needs_credential`: one field for `"bearer"`/`"header"` schemes,
 * username+password for `"basic"` (combined into the `"user:password"`
 * shape the backend expects — see `build_static_auth_header`'s docstring;
 * the employee never types or sees base64). Reuses `PasswordInput`
 * for every secret field, matching the admin's own static-key
 * field.
 *
 * One component per file (docs/claude-roles/CLAUDE-CODER.md).
 */
import type { CSSProperties, FormEvent } from "react";
import { useState } from "react";
import { chatButtonStyle } from "../chatControlStyles";
import PasswordInput from "./PasswordInput";

interface Props {
  serverName: string;
  scheme: "bearer" | "basic" | "header";
  /** Resolves to an error message string on failure, or void/undefined on success. */
  onSubmit: (credential: string) => Promise<string | undefined>;
  onDismiss: () => void;
  disabled?: boolean;
}

const inputStyle: CSSProperties = {
  width: "100%",
  minHeight: 36,
  border: "1px solid var(--color-border-dark)",
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  color: "var(--color-text-primary)",
  padding: "0 12px",
  fontSize: 13,
};

export default function CredentialForm({
  serverName,
  scheme,
  onSubmit,
  onDismiss,
  disabled,
}: Props) {
  const [username, setUsername] = useState("");
  const [secret, setSecret] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const isBasic = scheme === "basic";
  const busy = disabled || submitting;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (isBasic && (!username || !secret)) {
      setError("Username and password are both required.");
      return;
    }
    if (!isBasic && !secret) {
      setError("This field is required.");
      return;
    }
    // RFC 7617 forbids ":" in the userid — combining "a:b:pass" would have
    // the server parse it as user "a", password "b:pass". The password half MAY contain ":" freely.
    if (isBasic && username.includes(":")) {
      setError('Username must not contain ":".');
      return;
    }
    const credential = isBasic ? `${username}:${secret}` : secret;
    setSubmitting(true);
    setError(null);
    const result = await onSubmit(credential);
    setSubmitting(false);
    if (result) setError(result);
  }

  return (
    <form
      onSubmit={handleSubmit}
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 8,
        padding: "12px 16px",
        background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
        border: "1px solid var(--color-border-accent)",
        fontSize: 12,
        color: "var(--color-text-secondary)",
        lineHeight: 1.5,
      }}
    >
      <span>
        <strong style={{ color: "var(--color-text-primary)" }}>{serverName}</strong> needs your own
        credential to connect.
      </span>

      {isBasic ? (
        <>
          <input
            type="text"
            aria-label="Username"
            placeholder="Username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            disabled={busy}
            autoComplete="off"
            className="chat-field"
            style={inputStyle}
          />
          <PasswordInput
            aria-label="Password"
            placeholder="Password"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
            disabled={busy}
            autoComplete="off"
            className="chat-field"
            style={inputStyle}
          />
        </>
      ) : (
        <PasswordInput
          aria-label="Credential"
          placeholder="API key / token"
          value={secret}
          onChange={(e) => setSecret(e.target.value)}
          disabled={busy}
          autoComplete="off"
          className="chat-field"
          style={inputStyle}
        />
      )}

      {error && <span style={{ color: "var(--color-error)" }}>{error}</span>}

      <div style={{ display: "flex", gap: 8 }}>
        <button
          type="submit"
          disabled={busy}
          style={chatButtonStyle("primary", { small: true, disabled: busy })}
        >
          {submitting ? "Connecting…" : "Connect"}
        </button>
        <button
          type="button"
          onClick={onDismiss}
          disabled={submitting}
          style={chatButtonStyle("ghost", { small: true })}
        >
          Dismiss
        </button>
      </div>
    </form>
  );
}
