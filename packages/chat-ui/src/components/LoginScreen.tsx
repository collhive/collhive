/**
 * LoginScreen — shared, presentational login card.
 *
 * Presentational only — all auth logic lives in the shell (web, Electron).
 * Matches the visual design of apps/mobile/src/screens/SignInScreen.tsx.
 *
 * Conditional sections:
 *   - appDisplayName — shown when truthy
 *   - workspaceUrl   — shown when truthy
 *   - error          — shown when truthy
 *   - SSO button — shown only when onSsoSignIn is provided (was unconditional before; Electron's SsoScreen always passes it, so
 *     this is behavior-preserving there)
 *   - local email/password form — shown only when onLocalSignIn is provided.
 * Renders ABOVE the SSO button with an "or" divider
 *     between them when both are present, matching the admin portal's
 *     login page convention.
 *   - dev banner + button — shown only when onDevSignIn is provided
 *   - "Use a different workspace" button — shown only when onChangeWorkspace is provided
 */

import LocalLoginForm from "./LocalLoginForm";

interface Props {
  appDisplayName?: string | null;
  workspaceUrl?: string | null;
  onSsoSignIn?: () => void;
  ssoLabel?: string;
  /**
   * Local email/password sign-in. Resolves to an error
   * message string on failure (rendered in the local form's own error box),
   * or void/undefined on success (the caller is expected to navigate away).
   */
  onLocalSignIn?: (email: string, password: string) => Promise<string | void>;
  onDevSignIn?: () => void;
  onChangeWorkspace?: () => void;
  error?: string | null;
  loading?: boolean;
}

export default function LoginScreen({
  appDisplayName,
  workspaceUrl,
  onSsoSignIn,
  ssoLabel = "Sign in with SSO",
  onLocalSignIn,
  onDevSignIn,
  onChangeWorkspace,
  error,
  loading = false,
}: Props) {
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
        {/* Logo */}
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

        {/* App display name */}
        {appDisplayName ? (
          <div
            style={{
              fontSize: 20,
              fontWeight: 600,
              letterSpacing: "-0.01em",
              color: "var(--color-text-primary)",
              marginBottom: 0,
            }}
          >
            {appDisplayName}
          </div>
        ) : null}

        {/* Sign in heading */}
        <div
          style={{
            fontSize: 14,
            lineHeight: 1.5,
            color: "var(--color-text-secondary)",
            marginTop: 4,
            marginBottom: 24,
          }}
        >
          Sign in
        </div>

        {/* Workspace URL */}
        {workspaceUrl ? (
          <div
            style={{
              fontSize: 11,
              fontFamily: "monospace",
              color: "var(--color-text-secondary)",
              marginBottom: 20,
            }}
          >
            {workspaceUrl}
          </div>
        ) : null}

        {/* Error box */}
        {error ? (
          <div
            style={{
              backgroundColor: "color-mix(in srgb, var(--color-error) 6%, transparent)",
              padding: "8px 12px",
              border: "1px solid var(--color-error)",
              marginBottom: 12,
            }}
          >
            <div
              style={{
                color: "var(--color-error-on-elevated)",
                fontSize: 12,
                lineHeight: "18px",
              }}
            >
              {error}
            </div>
          </div>
        ) : null}

        {/* Local email/password form */}
        {onLocalSignIn ? <LocalLoginForm onLocalSignIn={onLocalSignIn} disabled={loading} /> : null}

        {/* Divider between the local form and SSO, only when both are shown */}
        {onLocalSignIn && onSsoSignIn ? (
          <div style={{ display: "flex", alignItems: "center", gap: 12, margin: "16px 0" }}>
            <div style={{ flex: 1, borderTop: "1px solid var(--color-border-dark)" }} />
            <span style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>or</span>
            <div style={{ flex: 1, borderTop: "1px solid var(--color-border-dark)" }} />
          </div>
        ) : null}

        {/* Primary SSO button — shown only when onSsoSignIn is provided */}
        {onSsoSignIn ? (
          <button
            type="button"
            onClick={onSsoSignIn}
            disabled={loading}
            aria-label={ssoLabel}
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
              cursor: loading ? "not-allowed" : "pointer",
              opacity: loading ? 0.6 : 1,
              marginBottom: 20,
            }}
          >
            {loading ? (
              <span
                role="status"
                aria-label="Loading"
                style={{
                  display: "inline-block",
                  width: 16,
                  height: 16,
                  border: "2px solid var(--color-on-accent)",
                  borderTopColor: "transparent",
                  borderRadius: "50%",
                  animation: "collhive-spin 0.7s linear infinite",
                }}
              />
            ) : (
              ssoLabel
            )}
          </button>
        ) : null}

        {/* Dev bypass section */}
        {onDevSignIn ? (
          <>
            <div
              style={{
                backgroundColor: "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)",
                padding: "8px 12px",
                border: "1px solid var(--color-border-accent)",
                margin: "16px 0 12px",
                textAlign: "center",
              }}
            >
              <div
                style={{
                  fontSize: 11,
                  color: "var(--color-accent-text)",
                }}
              >
                Dev bypass mode — do not use in production
              </div>
            </div>

            <button
              type="button"
              onClick={onDevSignIn}
              disabled={loading}
              aria-label="Sign in as dev admin"
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                width: "100%",
                minHeight: 44,
                backgroundColor: "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)",
                color: "var(--color-accent-text)",
                fontSize: 13,
                fontWeight: 600,
                letterSpacing: "0.02em",
                borderRadius: 0,
                border: "1px solid var(--color-border-accent)",
                cursor: loading ? "not-allowed" : "pointer",
                opacity: loading ? 0.6 : 1,
                marginBottom: 16,
              }}
            >
              {loading ? (
                <span
                  role="status"
                  aria-label="Loading"
                  style={{
                    display: "inline-block",
                    width: 16,
                    height: 16,
                    border: "2px solid var(--color-warm-authority)",
                    borderTopColor: "transparent",
                    borderRadius: "50%",
                    animation: "collhive-spin 0.7s linear infinite",
                  }}
                />
              ) : (
                "Sign in as dev admin"
              )}
            </button>
          </>
        ) : null}

        {/* Use a different workspace */}
        {onChangeWorkspace ? (
          <button
            type="button"
            onClick={onChangeWorkspace}
            disabled={loading}
            aria-label="Use a different workspace"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              width: "100%",
              padding: "10px 0",
              borderRadius: 0,
              border: "1px solid var(--color-border-dark)",
              background: "none",
              color: "var(--color-text-secondary)",
              fontSize: 12,
              cursor: loading ? "not-allowed" : "pointer",
              opacity: loading ? 0.6 : 1,
            }}
          >
            Use a different workspace
          </button>
        ) : null}
      </div>

      {/* Spinner keyframes — injected inline to avoid requiring a CSS import */}
      <style>{`
        @keyframes collhive-spin {
          to { transform: rotate(360deg); }
        }
      `}</style>
    </div>
  );
}
