/**
 * LocalLoginForm — email/password sign-in form.
 *
 * Extracted from LoginScreen.tsx (one component per file — docs/claude-roles/CLAUDE-CODER.md).
 * Presentational only: `onLocalSignIn` does the actual network call and
 * resolves to an error message string on failure, or void on success (the
 * caller navigates away).
 */

import type { CSSProperties, FormEvent } from "react";
import { useState } from "react";
import PasswordInput from "./PasswordInput";

interface Props {
  onLocalSignIn: (email: string, password: string) => Promise<string | void>;
  disabled: boolean;
}

export default function LocalLoginForm({ onLocalSignIn, disabled }: Props) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setLocalError(null);
    const result = await onLocalSignIn(email, password);
    setSubmitting(false);
    if (result) setLocalError(result);
  }

  const busy = disabled || submitting;
  // The shared `.chat-field` look (chat.css), 40px.
  const inputStyle: CSSProperties = { width: "100%", minHeight: 40 };

  return (
    <form
      onSubmit={handleSubmit}
      style={{ display: "flex", flexDirection: "column", gap: 12, marginBottom: 12 }}
    >
      {localError ? (
        <div
          style={{
            color: "var(--color-error)",
            fontSize: 12,
            marginBottom: 8,
          }}
        >
          {localError}
        </div>
      ) : null}
      <input
        type="email"
        aria-label="Email"
        placeholder="Email"
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        disabled={busy}
        required
        className="chat-field"
        style={inputStyle}
      />
      <PasswordInput
        aria-label="Password"
        placeholder="Password"
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        disabled={busy}
        required
        className="chat-field"
        style={inputStyle}
      />
      <button
        type="submit"
        disabled={busy}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: "100%",
          minHeight: 44,
          backgroundColor: "var(--color-warm-authority)",
          color: "var(--color-on-accent)",
          fontSize: 13,
          fontWeight: 600,
          letterSpacing: "0.02em",
          borderRadius: 0,
          border: "1px solid transparent",
          cursor: busy ? "not-allowed" : "pointer",
          opacity: busy ? 0.6 : 1,
        }}
      >
        Sign in
      </button>
    </form>
  );
}
