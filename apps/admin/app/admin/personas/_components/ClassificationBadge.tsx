/**
 * Two-state read-only / read-write badge for a persona-attached skill row. Fed the
 * server-RESOLVED `PersonaSkillSummary.mutating` (already fail-safe
 * collapsed across every declared tool — see
 * `backend/services/personas.py::_resolve_skill_classification`), unlike
 * the skill editor's own per-tool `SkillMutatingBadge`, which resolves
 * client-side per declared tool.
 */
export function ClassificationBadge({ mutating }: { mutating: boolean }) {
  const color = mutating ? "var(--color-attention)" : "var(--color-success)";
  // --pill-wash-attention/--pill-wash-success (globals.css), not a
  // literal color-mix() (caught by
  // the widened contrast walk's light-theme pass at 4.15:1, same
  // fill-vs-text-own-wash bug as StatusBadge/UserBadgePill): drops to transparent in light, keeps dark's literal
  // percentage unscoped.
  const background = mutating ? "var(--pill-wash-attention)" : "var(--pill-wash-success)";
  const label = mutating ? "read/write" : "read-only";
  return (
    <span
      className="shrink-0 rounded-none px-2 py-0.5 font-mono text-[10px]"
      style={{ color, background }}
    >
      {label}
    </span>
  );
}
