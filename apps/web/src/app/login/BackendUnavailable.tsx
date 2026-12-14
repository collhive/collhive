"use client";

export default function BackendUnavailable() {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        minHeight: "100vh",
        padding: "0 24px",
        gap: 16,
        fontFamily: "inherit",
        background: "var(--color-ink)",
        color: "var(--color-text-primary)",
      }}
    >
      <div style={{ fontSize: 14, fontWeight: 600, textAlign: "center" }}>
        Can&apos;t reach the server
      </div>
      <div
        style={{
          fontSize: 13,
          color: "var(--color-text-secondary)",
          textAlign: "center",
          maxWidth: 360,
          lineHeight: 1.6,
        }}
      >
        The backend may be unavailable or misconfigured. Check that the server is running and retry.
      </div>
      <a
        href="/login"
        style={{
          marginTop: 8,
          padding: "8px 20px",
          background: "var(--color-warm-authority)",
          color: "var(--color-on-accent)",
          fontSize: 13,
          fontWeight: 600,
          textDecoration: "none",
          letterSpacing: "0.03em",
        }}
      >
        Retry
      </a>
    </div>
  );
}
