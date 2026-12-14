"use client";

/** The small uppercase heading of one section in the group editor. */
export function GroupSectionHeading({ children }: { children: React.ReactNode }) {
  return (
    <h3
      className="text-xs font-semibold uppercase"
      style={{ letterSpacing: "0.04em", color: "var(--color-text-secondary)" }}
    >
      {children}
    </h3>
  );
}
