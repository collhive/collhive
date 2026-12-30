import type { ModelChainUsage } from "@collhive/types";

/**
 * Helpers for the Chains tab's error states — not
 * components. The api-client throws `ApiError {status, detail}`; a refused
 * chain delete is a 409 whose `detail` is `ModelChainDeleteBlockers`
 * (`{usages: ModelChainUsage[]}`), every other error a plain string.
 */

/** The settings that use a chain, when *e* is the in-use 409; else null. */
export function deleteRefusalUsages(e: unknown): ModelChainUsage[] | null {
  if (!e || typeof e !== "object" || (e as { status?: unknown }).status !== 409) return null;
  const detail = (e as { detail?: unknown }).detail;
  if (
    detail &&
    typeof detail === "object" &&
    Array.isArray((detail as { usages?: unknown }).usages)
  ) {
    return (detail as { usages: ModelChainUsage[] }).usages;
  }
  return null;
}

const KIND_LABELS: Record<ModelChainUsage["kind"], string> = {
  persona: "Persona",
  persona_check: "Persona",
  skill: "Skill",
  system: "Model setting",
};

/** "Persona: Finance", "Model setting: Supervisor" — one line per usage. */
export function usageLabel(usage: ModelChainUsage): string {
  const kind = KIND_LABELS[usage.kind];
  return `${kind}: ${usage.name}`;
}
