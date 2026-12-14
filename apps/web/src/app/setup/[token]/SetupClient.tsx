"use client";

/**
 * SetupClient — set the first password for a local account.
 *
 * Consumes the one-time setup link's token via POST /api/auth/local/setup,
 * with the token in the BODY, never the URL (a
 * token in the URL lands in every backend access-log/exception-log line by
 * construction). This PAGE's own URL still carries the token
 * (`/setup/{token}`) — that IS the one-time link — only the call this
 * component makes to the backend moved the token off the URL. On success,
 * shows a link to /login rather than auto-logging in — setup and login
 * are deliberately separate steps (mirrors the bootstrap-link -> set
 * password -> log in flow the e2e specs pin).
 */

import { PasswordInput } from "@collhive/chat-ui";
import type { FormEvent } from "react";
import { useState } from "react";

interface Props {
  token: string;
}

const MIN_PASSWORD_LENGTH = 12;

export default function SetupClient({ token }: Props) {
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(false);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);

    if (password.length < MIN_PASSWORD_LENGTH) {
      setError(`Password must be at least ${MIN_PASSWORD_LENGTH} characters long`);
      return;
    }
    if (password !== confirmPassword) {
      setError("Passwords do not match");
      return;
    }

    setSubmitting(true);
    try {
      const resp = await fetch("/api/auth/local/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, password }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        setError(body?.detail ?? "This setup link is invalid or has expired.");
        return;
      }
      setDone(true);
    } catch {
      setError("Could not reach the server. Please try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div
      style={{
        display: "flex",
        flex: 1,
        minHeight: "100vh",
        alignItems: "center",
        justifyContent: "center",
        backgroundColor: "var(--color-ink)",
        padding: "0 24px",
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: 400,
          backgroundColor: "var(--color-surface)",
          padding: 32,
          border: "1px solid var(--color-border-dark)",
        }}
      >
        <div
          style={{
            fontSize: 11,
            fontFamily: "monospace",
            letterSpacing: "0.18em",
            color: "var(--color-accent-text)",
            marginBottom: 12,
            textTransform: "uppercase",
          }}
        >
          COLLHIVE
        </div>
        <div
          style={{
            fontSize: 14,
            lineHeight: 1.5,
            color: "var(--color-text-secondary)",
            marginBottom: 24,
          }}
        >
          Set your password
        </div>

        {done ? (
          <>
            <p style={{ color: "var(--color-text-primary)", fontSize: 13, marginBottom: 16 }}>
              Your password has been set. You can now sign in.
            </p>
            <a
              href="/login"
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
                textDecoration: "none",
              }}
            >
              Go to sign in
            </a>
          </>
        ) : (
          <form
            onSubmit={handleSubmit}
            style={{ display: "flex", flexDirection: "column", gap: 12 }}
          >
            {error ? (
              <div role="alert" style={{ color: "var(--color-error)", fontSize: 12 }}>
                {error}
              </div>
            ) : null}
            <PasswordInput
              aria-label="New password"
              placeholder="New password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={submitting}
              required
              className="chat-field"
              style={{ width: "100%", minHeight: 40 }}
            />
            <PasswordInput
              aria-label="Confirm password"
              placeholder="Confirm password"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              disabled={submitting}
              required
              className="chat-field"
              style={{ width: "100%", minHeight: 40 }}
            />
            <button
              type="submit"
              disabled={submitting}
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
                cursor: submitting ? "not-allowed" : "pointer",
                opacity: submitting ? 0.6 : 1,
              }}
            >
              Set password
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
