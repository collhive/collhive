/**
 * Shared helpers for the skill editor's declared-tools checklist. Pure functions, no React — kept separate from
 * `SkillToolsChecklist.tsx`/`SkillForm.tsx` so the classification math has
 * one home instead of being re-derived in each component that needs it.
 */

/** Composite key for one declared (server, tool) pair, matching
 * `BulkAddTools.tsx`'s `skillToolKey` convention (`|` is safe — a UUID
 * cannot contain it). Re-declared here (not imported from a component
 * file) so this module stays component-free. */
export function declaredKey(mcpServerId: string, mcpTool: string): string {
  return `${mcpServerId}|${mcpTool}`;
}

/** Inverse of {@link declaredKey}. */
export function parseDeclaredKey(key: string): { mcpServerId: string; mcpTool: string } {
  const sep = key.indexOf("|");
  return { mcpServerId: key.slice(0, sep), mcpTool: key.slice(sep + 1) };
}

/**
 * Resolve what dispatch would actually use for one declared tool: its own
 * override if set, else the tool's server-inferred classification (from
 * `ToolOut.mutating`) — mirrors
 * `backend.agents.groups.base._mutating_for_call` (override wins outright;
 * otherwise resolved live via `infer_mutating`). `null` means genuinely
 * unclassified either way.
 */
export function resolveClassification(
  declaredMutating: boolean | null | undefined,
  inferredMutating: boolean | null | undefined
): boolean | null {
  if (declaredMutating !== null && declaredMutating !== undefined) return declaredMutating;
  return inferredMutating ?? null;
}

/** Two-state label for a resolved classification, e.g. (`freebusy.query — read-only`, `events.insert
 * — mutating`) — fail-safe: only an explicit `false` reads as read-only,
 * `true` OR still-unresolved `null` both read as mutating. */
export function classificationLabel(resolved: boolean | null): {
  label: "read-only" | "mutating";
  color: string;
  background: string;
} {
  if (resolved === false) {
    return {
      label: "read-only",
      color: "var(--color-success)",
      background: "color-mix(in srgb, var(--color-success) 12%, transparent)",
    };
  }
  return {
    label: "mutating",
    color: "var(--color-attention)",
    background: "color-mix(in srgb, var(--color-attention) 12%, transparent)",
  };
}

/**
 * A skill-level "Effective classification" summary — fail-safe: any entry
 * that is not EXPLICITLY `mutating=False` makes the whole thing mutating. A
 * zero-length input is read-only: a skill with no tools runs as
 * one tools-free model call and can never write — the backend's
 * `blocked_write_tools` preview agrees. Callers show "no tools" for that
 * case rather than a classification.
 *
 * Deliberately generic over WHAT `mutating` means — the original
 * spec read literally ("any declared tool that is not explicitly
 * mutating=False") as the tool's own STORED override, and that is exactly
 * right for a caller with no cheaper alternative (`SkillsPageInner`'s
 * list-row badge, which would otherwise need a per-tool manifest fetch per
 * skill row — not changed
 * here). But that basis produces a WRONG
 * answer for the editor's own "Effective classification" line, because the
 * per-tool rows right next to it already show the fully RESOLVED
 * (override-or-inferred) classification: a declared tool with no override
 * that happens to resolve read-only shows "read-only" on its own row while
 * the stored-value-only formula still counted it as mutating — the skill
 * line said "read-only automations will refuse this skill" while dispatch
 * would actually allow it. `SkillForm.tsx` therefore feeds this function
 * the RESOLVED value per declared tool (via {@link resolveClassification}),
 * not the raw override — the function itself doesn't care which basis a
 * caller uses, only that fail-safe direction is applied to whatever it's
 * given.
 */
export function effectiveMutating(tools: { mutating: boolean | null }[]): boolean {
  if (tools.length === 0) return false;
  return !tools.every((t) => t.mutating === false);
}
