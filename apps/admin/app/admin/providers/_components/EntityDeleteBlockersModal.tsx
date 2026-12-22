"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ModelChainRemoval, ModelDeleteChainImpact } from "@collhive/types";
import { AlertTriangle } from "lucide-react";
import { useEffect, useState } from "react";
import { BlockerItem } from "./BlockerItem";
import { ChainImpactNote } from "./ChainImpactNote";

/**
 * Shared behind `RemoveModelModal`/`RemoveProviderModal`
 * (jscpd close-out: the two files were a 107-line, byte-for-byte-except-
 * entity-name clone of each other — `ModelDeleteBlockers`/
 * `ProviderDeleteBlockers` are the identical shape under two names, see
 * `packages/types/index.ts`). Same dual-state body (confirm ⇄ blockers
 * list) shape both describe — see those two files'
 * own header comments for the design history; this is that shape,
 * extracted once instead of carried twice.
 */
export interface EntityDeleteBlockers {
  audit_history: boolean;
  /** The system settings (`supervisor`, `admin_agent`, `title_generator`,
   * `guard`, `summary`) whose model list holds the model — directly or through a chain
   * */
  system_assignments: string[];
  /** The lists that hold the model; `via_chain` names the chain the list
   * holds it through (absent / null: the list names the model itself). */
  persona_assignments: Array<{ id: string; name: string; via_chain?: string | null }>;
  skill_assignments: Array<{ id: string; name: string; via_chain?: string | null }>;
}

/** How the Models page names a system setting. */
const SYSTEM_SETTING_NAMES: Record<string, string> = {
  supervisor: "Supervisor",
  admin_agent: "Studio Assistant",
  title_generator: "Conversation title",
  guard: "Guard",
  summary: "Conversation summary",
};

/** "Finance" or "Finance (through the chain EU only)". */
const assignmentName = (a: { name: string; via_chain?: string | null }) =>
  a.via_chain ? `${a.name} (through the chain ${a.via_chain})` : a.name;

export function EntityDeleteBlockersModal({
  titleText,
  description,
  auditHistoryNote,
  deleteFn,
  impactFn,
  onClose,
  onRemoved,
}: {
  /** "Remove model" / "Remove provider". */
  titleText: string;
  /** The confirm-state body — entity-specific wording (name, extra consequences). */
  description: React.ReactNode;
  /** The audit_history blocker's own explanatory line — entity-specific noun. */
  auditHistoryNote: string;
  deleteFn: () => Promise<void>;
  /** The server's dry run of what the delete does to model chains — fetched on open and shown under the description. */
  impactFn?: () => Promise<ModelDeleteChainImpact>;
  onClose: () => void;
  onRemoved: () => void;
}) {
  const [removing, setRemoving] = useState(false);
  const [blockers, setBlockers] = useState<EntityDeleteBlockers | null>(null);
  const [chainRemovals, setChainRemovals] = useState<ModelChainRemoval[]>([]);
  // The chain dry run: Remove waits until it settles, so the
  // admin never confirms before seeing which chains the delete touches; a
  // failed check is said and does not block the delete.
  const [chainCheck, setChainCheck] = useState<"checking" | "done" | "failed">(
    impactFn ? "checking" : "done"
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: fetched once per open — callers pass a fresh closure every render.
  useEffect(() => {
    if (!impactFn) return;
    let cancelled = false;
    impactFn()
      .then((impact) => {
        if (cancelled) return;
        setChainRemovals(impact.removed_from_chains);
        setChainCheck("done");
      })
      .catch(() => {
        if (!cancelled) setChainCheck("failed");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleRemove() {
    setRemoving(true);
    setBlockers(null);
    try {
      await deleteFn();
      onRemoved();
    } catch (err: unknown) {
      if (
        err &&
        typeof err === "object" &&
        "status" in err &&
        (err as { status: number }).status === 409
      ) {
        const detail = (err as { detail?: unknown }).detail;
        if (detail && typeof detail === "object") {
          setBlockers(detail as EntityDeleteBlockers);
        }
      }
    } finally {
      setRemoving(false);
    }
  }

  const title = (
    <span className="flex items-center gap-3">
      <span
        className="flex h-8 w-8 items-center justify-center rounded-none"
        style={{ background: "color-mix(in srgb, var(--color-error) 12%, transparent)" }}
      >
        <AlertTriangle size={16} style={{ color: "var(--color-error)" }} />
      </span>
      {titleText}
    </span>
  );

  if (blockers) {
    return (
      <ConfirmModal
        title={title}
        onCancel={onClose}
        showCloseButton
        maxWidth={448}
        footer={
          <div className="flex justify-end">
            <button
              type="button"
              onClick={onClose}
              className="rounded-none border px-4 py-2 text-xs font-semibold uppercase tracking-wider transition-colors"
              style={{
                borderColor: "var(--color-border-dark)",
                color: "var(--color-text-secondary)",
              }}
            >
              Close
            </button>
          </div>
        }
      >
        <p className="mb-4 text-sm font-medium" style={{ color: "var(--color-error)" }}>
          Cannot remove — take it out of these model lists first:
        </p>

        <div className="space-y-3">
          {blockers.audit_history && (
            <BlockerItem title="Audit history">{auditHistoryNote}</BlockerItem>
          )}
          {blockers.system_assignments.length > 0 && (
            <BlockerItem title="System assignments">
              In the model list of:{" "}
              {blockers.system_assignments.map((s) => SYSTEM_SETTING_NAMES[s] ?? s).join(", ")}.
              Change them on the Models page.
            </BlockerItem>
          )}
          {blockers.persona_assignments.length > 0 && (
            <BlockerItem title="Persona assignments">
              In the model list of:{" "}
              {blockers.persona_assignments.slice(0, 5).map(assignmentName).join(", ")}
              {blockers.persona_assignments.length > 5 &&
                ` (+${blockers.persona_assignments.length - 5} more)`}
              . Change each persona's models on the Personas page.
            </BlockerItem>
          )}
          {blockers.skill_assignments.length > 0 && (
            <BlockerItem title="Skill assignments">
              In the model override of:{" "}
              {blockers.skill_assignments.slice(0, 5).map(assignmentName).join(", ")}
              {blockers.skill_assignments.length > 5 &&
                ` (+${blockers.skill_assignments.length - 5} more)`}
              . Change each skill's override on the Skills page.
            </BlockerItem>
          )}
        </div>
      </ConfirmModal>
    );
  }

  return (
    <ConfirmModal
      title={title}
      description={description}
      onCancel={onClose}
      onConfirm={handleRemove}
      confirmLabel="Remove"
      busyLabel="Removing…"
      variant="danger"
      busy={removing}
      confirmDisabled={chainCheck === "checking"}
      showCloseButton
      maxWidth={448}
    >
      {chainCheck === "checking" && (
        <p
          className="mt-3 text-sm"
          role="status"
          data-testid="chain-check-pending"
          style={{ color: "var(--color-text-muted)" }}
        >
          Checking chains…
        </p>
      )}
      {chainCheck === "failed" && (
        <p
          className="mt-3 text-sm"
          role="status"
          data-testid="chain-check-failed"
          style={{ color: "var(--color-warning)" }}
        >
          Couldn’t check chains — removing it still takes it out of any chain that holds it.
        </p>
      )}
      <ChainImpactNote removals={chainRemovals} />
    </ConfirmModal>
  );
}
