/** A small uppercase heading inside an environment form section. */
export function SubHeading({ children }: { children: React.ReactNode }) {
  return (
    <h4
      className="text-[11px] font-semibold uppercase tracking-wider"
      style={{ color: "var(--color-text-secondary)" }}
    >
      {children}
    </h4>
  );
}
