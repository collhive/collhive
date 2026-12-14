"use client";

import type { ModelChainRemoval } from "@collhive/types";

/**
 * The remove confirms' chain line: a model delete
 * is never blocked by a chain — the model leaves every chain that holds it.
 * Which chains, and which are left empty, is the SERVER's answer (the
 * `delete-impact` dry run, `backend.services.model_chains.
 * chains_losing_members`); this only words it. Renders nothing when no
 * chain is affected.
 */
export function ChainImpactNote({ removals }: { removals: readonly ModelChainRemoval[] }) {
  if (removals.length === 0) return null;
  const names = removals.map((r) => r.name).join(", ");
  const emptied = removals.filter((r) => r.left_empty).map((r) => r.name);
  return (
    <p
      className="mt-3 text-sm"
      data-testid="chain-impact-note"
      style={{ color: "var(--color-text-secondary)" }}
    >
      It will also be removed from {removals.length === 1 ? "the chain" : "the chains"} {names}.
      {emptied.length > 0 && ` ${emptied.join(", ")} will be left with no models.`}
    </p>
  );
}
