interface BlockBreadcrumbProps {
  /** The current leaf — a block's display name, or "New block". */
  current: string;
}

/**
 * "Automations › Blocks › <current>" breadcrumb above the block editor panel. Mirrors `../../skills/_components/SkillBreadcrumb.tsx` exactly,
 * scoped to this page the same way that one is scoped to Skills.
 */
export function BlockBreadcrumb({ current }: BlockBreadcrumbProps) {
  return (
    <div className="mb-1.5 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
      Automations <span style={{ opacity: 0.6 }}>&rsaquo;</span> Blocks{" "}
      <span style={{ opacity: 0.6 }}>&rsaquo;</span>{" "}
      <span style={{ color: "var(--color-text-secondary)" }}>{current}</span>
    </div>
  );
}
