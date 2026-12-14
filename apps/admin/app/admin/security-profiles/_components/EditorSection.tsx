/** A titled block inside the security-profile editor. */
export function EditorSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="flex flex-col gap-3">
      <h3
        className="text-[11px] font-semibold uppercase tracking-wider"
        style={{ color: "var(--color-text-secondary)" }}
      >
        {title}
      </h3>
      {children}
    </section>
  );
}
