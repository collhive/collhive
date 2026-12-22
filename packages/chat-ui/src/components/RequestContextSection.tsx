import type { ReactNode } from "react";

/** One titled section of the DEBUG "Context sent" block. */
export default function RequestContextSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <div style={{ padding: "6px 8px", borderTop: "1px solid var(--color-border-dark)" }}>
      <div
        style={{
          color: "var(--color-text-primary)",
          letterSpacing: "0.06em",
          textTransform: "uppercase",
          marginBottom: 3,
        }}
      >
        {title}
      </div>
      {children}
    </div>
  );
}
