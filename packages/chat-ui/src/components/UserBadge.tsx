import type { RefObject } from "react";

interface Props {
  displayName: string | null | undefined;
  email: string | null | undefined;
  onClick: () => void;
  badgeRef: RefObject<HTMLButtonElement | null>;
}

export default function UserBadge({ displayName, email, onClick, badgeRef }: Props) {
  if (!displayName) return null;
  return (
    <button
      ref={badgeRef}
      type="button"
      title={email ?? undefined}
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      style={{
        fontSize: 11,
        fontFamily: "var(--font-mono)",
        color: "var(--color-text-secondary)",
        letterSpacing: "0.05em",
        cursor: "pointer",
        maxWidth: 200,
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
        background: "none",
        border: "1px solid transparent",
        height: 30,
        padding: "0 8px",
        userSelect: "none",
      }}
      onMouseEnter={(e) => {
        const el = e.currentTarget as HTMLButtonElement;
        el.style.background = "color-mix(in srgb, var(--color-text-primary) 6%, transparent)";
        el.style.borderColor = "var(--color-border-dark)";
        el.style.color = "var(--color-text-primary)";
      }}
      onMouseLeave={(e) => {
        const el = e.currentTarget as HTMLButtonElement;
        el.style.background = "none";
        el.style.borderColor = "transparent";
        el.style.color = "var(--color-text-secondary)";
      }}
    >
      {displayName}
    </button>
  );
}
