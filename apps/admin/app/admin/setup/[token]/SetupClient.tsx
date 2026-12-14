"use client";

/**
 * SetupClient — set the first password for a local admin account
 * Used by the bootstrap-admin one-time setup link.
 *
 * Consumes POST /api/auth/local/setup, with the token in the BODY, never
 * the URL (a token in the URL lands in every
 * backend access-log/exception-log line by construction). This PAGE's own
 * URL still carries the token (`/admin/setup/{token}`) — that IS the
 * one-time link — only the call this component makes to the backend
 * moved the token off the URL. On success, links to /admin/login rather
 * than auto-logging in — setup and login are deliberately separate steps.
 */

import type { FormEvent } from "react";
import { useState } from "react";
import { BrandMark } from "../../_components/BrandMark";
import { PasswordInput } from "../../_components/PasswordInput";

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
      className="flex flex-1 items-center justify-center"
      style={{ background: "var(--color-ink)" }}
    >
      <div
        className="w-full max-w-sm rounded-none border p-8 shadow-2xl"
        style={{ background: "var(--color-surface)", borderColor: "var(--color-border-dark)" }}
      >
        <div className="mb-6 flex items-center gap-3">
          <BrandMark className="h-6 w-6" />
          <span
            className="text-sm font-bold text-[var(--color-text-primary)]"
            style={{ letterSpacing: "0.12em" }}
          >
            COLLHIVE STUDIO
          </span>
        </div>
        <div className="mb-5 text-sm" style={{ color: "var(--color-text-secondary)" }}>
          Set your admin password
        </div>

        {done ? (
          <>
            <p className="mb-4 text-sm" style={{ color: "var(--color-text-primary)" }}>
              Your password has been set. You can now sign in.
            </p>
            <a
              href="/admin/login"
              className="flex w-full items-center justify-center rounded-none px-4 py-2.5 text-sm font-semibold text-[var(--color-on-accent)] hover:opacity-90"
              style={{ background: "var(--color-warm-authority)" }}
            >
              Go to sign in
            </a>
          </>
        ) : (
          <form onSubmit={handleSubmit} className="space-y-3">
            {error ? (
              <div className="text-xs" style={{ color: "var(--color-error)" }}>
                {error}
              </div>
            ) : null}
            <PasswordInput
              id="setup-new-password"
              aria-label="New password"
              placeholder="New password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={submitting}
              required
              className="w-full rounded-none px-4 py-2.5 text-sm"
              style={{
                minHeight: 40,
                padding: "0 16px",
                background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
                color: "var(--color-text-primary)",
                border: "1px solid var(--color-border-dark)",
              }}
            />
            <PasswordInput
              id="setup-confirm-password"
              aria-label="Confirm password"
              placeholder="Confirm password"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              disabled={submitting}
              required
              className="w-full rounded-none px-4 py-2.5 text-sm"
              style={{
                minHeight: 40,
                padding: "0 16px",
                background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
                color: "var(--color-text-primary)",
                border: "1px solid var(--color-border-dark)",
              }}
            />
            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded-none px-4 py-2.5 text-sm font-semibold text-[var(--color-on-accent)] transition-opacity hover:opacity-90 disabled:opacity-50"
              style={{ background: "var(--color-warm-authority)" }}
            >
              Set password
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
