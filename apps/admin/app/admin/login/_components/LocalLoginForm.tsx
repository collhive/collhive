"use client";

import { useRouter } from "next/navigation";
import type { FormEvent } from "react";
import { useState } from "react";
import { useAuth } from "@/lib/auth";
import { PasswordInput } from "../../_components/PasswordInput";

/**
 * LocalLoginForm — email/password sign-in for the admin portal.
 *
 * Mints a CollHive bearer session (the SAME session mechanism Electron/mobile
 * already use via /api/auth/native/exchange — never a second session type)
 * and stores it via the existing AuthProvider token context, exactly like
 * the dev-bypass and OIDC paths already do.
 */
export function LocalLoginForm() {
  const router = useRouter();
  const { setToken } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const resp = await fetch("/api/auth/local/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, transport: "bearer" }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        setError(body?.detail ?? "Invalid email or password");
        return;
      }
      const body = await resp.json();
      setToken(body.token);
      router.push("/admin");
    } catch {
      setError("Could not reach the server. Please try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-3">
      {error ? (
        <div className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </div>
      ) : null}
      <input
        type="email"
        aria-label="Email"
        placeholder="Email"
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        disabled={submitting}
        required
        className="w-full rounded-none px-4 py-2.5 text-sm"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
          color: "var(--color-text-primary)",
          border: "1px solid var(--color-border-dark)",
        }}
      />
      <PasswordInput
        id="local-login-password"
        aria-label="Password"
        placeholder="Password"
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
      <button
        type="submit"
        disabled={submitting}
        className="w-full rounded-none px-4 py-2.5 text-sm font-semibold text-[var(--color-on-accent)] transition-opacity hover:opacity-90 disabled:opacity-50"
        style={{ background: "var(--color-warm-authority)" }}
      >
        Sign in
      </button>
    </form>
  );
}
