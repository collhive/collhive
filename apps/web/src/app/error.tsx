"use client";

import { useEffect } from "react";

interface Props {
  error: Error & { digest?: string };
  reset: () => void;
}

export default function ErrorBoundary({ error, reset }: Props) {
  useEffect(() => {
    console.error("[collhive web] Root error:", error);
  }, [error]);

  return (
    <div
      style={{
        padding: "48px 32px",
        maxWidth: 560,
        margin: "0 auto",
        fontFamily: "inherit",
        color: "var(--color-text-primary)",
        background: "var(--color-ink)",
        minHeight: "100dvh",
      }}
    >
      <h1 style={{ fontSize: 22, fontWeight: 500, marginBottom: 12 }}>
        CollHive is having trouble loading.
      </h1>
      <p style={{ color: "var(--color-text-secondary)", marginBottom: 24 }}>
        Check your network connection and try refreshing.
      </p>
      <button
        type="button"
        onClick={() => {
          try {
            reset();
          } catch {
            window.location.reload();
          }
        }}
        style={{
          padding: "10px 20px",
          background: "var(--color-warm-authority)",
          color: "var(--color-on-accent)",
          border: "none",
          fontSize: 13,
          fontWeight: 600,
          letterSpacing: "0.02em",
          cursor: "pointer",
        }}
      >
        Refresh
      </button>
      <details style={{ marginTop: 32, fontSize: 12, color: "var(--color-text-secondary)" }}>
        <summary style={{ cursor: "pointer" }}>Technical details</summary>
        <pre
          style={{
            marginTop: 8,
            padding: "8px 12px",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            fontFamily: "var(--font-mono)",
            color: "var(--color-text-primary)",
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
          }}
        >
          {error.message}
        </pre>
      </details>
    </div>
  );
}
