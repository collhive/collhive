"use client";

/**
 * Small, quiet per-skill indicator of the `mutating` classification.
 *
 * Exists because `retry_read_only` (the tool-error-policy default) only ever
 * retries a skill classified `mutating=false` — an unclassified (`NULL`)
 * skill is fail-safe-treated as mutating and is NEVER retried. Left
 * unsurfaced, that reads as "the policy setting does nothing" for any
 * unclassified skill. This badge makes the classification visible in the
 * skill list itself, not just per-tool inside the editor
 * (`SkillToolsChecklist`'s resolved classification labels). The per-skill override CONTROL (`SkillMutatingSelect`) was removed
 * (the override is scoped per declaration, not per skill);
 * this display-only badge survived and is now fed the skill's EFFECTIVE
 * classification (`declaredTools.ts`'s `effectiveMutating`), not a single
 * tool's raw value.
 */

interface SkillMutatingBadgeProps {
  mutating: boolean | null | undefined;
}

const CONFIG = {
  "read-only": {
    label: "read-only",
    title: "Read-only — eligible for automatic retry on tool error.",
    color: "var(--color-text-muted)",
  },
  writes: {
    label: "writes",
    // Hedged, not asserted: this badge is fed the skill's EFFECTIVE
    // classification computed from STORED overrides only
    // (declaredTools.ts's effectiveMutating, as SkillsPageInner.tsx
    // calls it) — a declared tool with NO override that happens to
    // resolve read-only via live inference still counts as "writes" here,
    // because nothing has explicitly certified it read-only. That same
    // gap means the retry claim can't be stated as fact either: retry
    // decisions (backend.agents.groups.base._should_retry_tool_error) go
    // by each tool's own RESOLVED value, not this badge, so a "writes"
    // skill can still contain a tool that gets retried under the default
    // retry_read_only policy. The editor's own per-tool rows resolve
    // override ?? inferred and can legitimately disagree (see UX.md's
    // "Admin Portal — Skill editor" section) — this copy defers to
    // them instead of asserting a fact dispatch might not agree with.
    title:
      "Mutating by stored override — at least one declared tool has no explicit read-only " +
      "override. Whether any of its tools are actually retried on a failed call depends on " +
      "each tool's own resolved classification and the configured tool-error policy, not this " +
      "badge. Open the skill to see each tool's live-resolved classification.",
    color: "var(--color-attention)",
  },
  // Unreachable from this badge's one current caller (SkillsPageInner.tsx
  // always passes effectiveMutating's boolean, never null/undefined) — kept
  // for type-safety and any future direct caller, not dead by oversight.
  unclassified: {
    label: "unclassified",
    title: "Unclassified — treated as mutating (fail-safe). Never retried on tool error.",
    color: "var(--color-text-muted)",
  },
} as const;

function classify(mutating: boolean | null | undefined): keyof typeof CONFIG {
  if (mutating === false) return "read-only";
  if (mutating === true) return "writes";
  return "unclassified";
}

export function SkillMutatingBadge({ mutating }: SkillMutatingBadgeProps) {
  const key = classify(mutating);
  const { label, title, color } = CONFIG[key];

  return (
    <span
      className="shrink-0 rounded-none border px-1.5 py-0.5 text-xs leading-none"
      style={{
        borderColor: color,
        color,
        fontSize: "0.6rem",
        opacity: key === "unclassified" ? 0.6 : 0.85,
        borderStyle: key === "unclassified" ? "dashed" : "solid",
      }}
      title={title}
      data-agent-id={`skill-mutating-badge-${key}`}
    >
      {label}
    </span>
  );
}
