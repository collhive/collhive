interface SkillBreadcrumbProps {
  /** The current leaf — a skill's display name, or "New skill". */
  current: string;
}

/**
 * "Automations › Skills › <current>" breadcrumb above the editor panel (the design's own
 * breadcrumb was left to the skill editor; see
 * UX.md's "Admin Portal — Automations section shell" note).
 */
export function SkillBreadcrumb({ current }: SkillBreadcrumbProps) {
  return (
    <div className="mb-1.5 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
      Automations <span style={{ opacity: 0.6 }}>&rsaquo;</span> Skills{" "}
      <span style={{ opacity: 0.6 }}>&rsaquo;</span>{" "}
      <span style={{ color: "var(--color-text-secondary)" }}>{current}</span>
    </div>
  );
}
