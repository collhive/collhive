import { loadBranding } from "../../lib/branding";

export default async function SignedOutPage() {
  const result = await loadBranding();
  const displayName = result.ok ? result.branding.displayName : "CollHive";

  return (
    <div
      style={{
        padding: "48px 32px",
        maxWidth: 480,
        margin: "0 auto",
        fontFamily: "inherit",
        color: "var(--color-text-primary)",
        background: "var(--color-ink)",
        minHeight: "100dvh",
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
      }}
    >
      <p
        style={{
          fontSize: 13,
          fontWeight: 600,
          letterSpacing: "0.1em",
          textTransform: "uppercase",
          color: "var(--color-text-secondary)",
          marginBottom: 16,
        }}
      >
        {displayName}
      </p>
      <h1 style={{ fontSize: 24, fontWeight: 500, marginBottom: 12, margin: "0 0 12px" }}>
        You&apos;ve signed out.
      </h1>
      <p style={{ color: "var(--color-text-secondary)", marginBottom: 32, margin: "0 0 32px" }}>
        Your session has ended. Sign in again to continue.
      </p>
      <a
        href="/login"
        style={{
          display: "inline-block",
          padding: "10px 24px",
          background: "var(--color-warm-authority)",
          color: "var(--color-on-accent)",
          border: "none",
          fontSize: 13,
          fontWeight: 600,
          letterSpacing: "0.02em",
          textDecoration: "none",
          cursor: "pointer",
          alignSelf: "flex-start",
        }}
      >
        Sign in
      </a>
    </div>
  );
}
