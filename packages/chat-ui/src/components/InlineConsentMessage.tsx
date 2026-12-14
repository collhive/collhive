import { TriangleAlert } from "lucide-react";

interface Props {
  serverName: string;
  onConnect: () => void;
  onDismiss: () => void;
}

export default function InlineConsentMessage({ serverName, onConnect, onDismiss }: Props) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 12,
        padding: "12px 16px",
        background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
        border: "1px solid var(--color-border-accent)",
        fontSize: 12,
        color: "var(--color-text-secondary)",
        lineHeight: 1.5,
      }}
    >
      <span style={{ display: "flex", alignItems: "flex-start", gap: 6 }}>
        <TriangleAlert
          size={14}
          strokeWidth={1.8}
          aria-hidden="true"
          style={{ color: "var(--color-accent-text)", flexShrink: 0, marginTop: 2 }}
        />
        <span>
          <strong style={{ color: "var(--color-text-primary)" }}>{serverName}</strong> is not
          connected. You previously declined to authorize on this device.
        </span>
      </span>
      <div style={{ display: "flex", gap: 8 }}>
        <button
          type="button"
          onClick={onConnect}
          style={{
            padding: "5px 12px",
            border: "none",
            background: "var(--color-warm-authority)",
            color: "var(--color-on-accent)",
            fontSize: 11,
            fontWeight: 600,
            cursor: "pointer",
          }}
        >
          Connect {serverName}
        </button>
        <button
          type="button"
          onClick={onDismiss}
          style={{
            padding: "5px 12px",
            border: "1px solid var(--color-border-dark)",
            background: "transparent",
            color: "var(--color-text-secondary)",
            fontSize: 11,
            cursor: "pointer",
          }}
        >
          Dismiss
        </button>
      </div>
    </div>
  );
}
