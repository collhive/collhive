import type { CollHiveClient } from "@collhive/api-client";
import type { AutomationOut, StepToolAsksOut } from "@collhive/types";
import { useCallback, useEffect, useRef, useState } from "react";

export interface AutomationToolApprovals {
  /** The steps that still have a tool needing approval, titled by their real position. */
  hintSteps: { stepId: string; title: string }[];
  /** Every action step with a tool to approve, approved or not (the entry that
   * opens the dialog to see and revoke), titled by its real position. */
  toolSteps: { stepId: string; title: string; needs: boolean }[];
  /** The step's entry for the composer's step panel; null for a step with nothing to approve. */
  entryFor: (stepId: string) => { needs: boolean; onOpen: () => void } | null;
  /** The step whose approval dialog is open, with what it lists; null when none is. */
  open: { stepId: string; asks: StepToolAsksOut } | null;
  busy: boolean;
  error: string | null;
  /** Re-read every action step's tools; with `prompt`, open the dialog for steps that need it. */
  refresh: (target: AutomationOut, prompt: boolean) => Promise<void>;
  openStep: (stepId: string) => void;
  close: () => void;
  approve: (tools: { mcp_server_id: string; mcp_tool: string }[]) => Promise<void>;
}

/**
 * The owner's approval of the tools a step of their OWN automation may use although they
 * write or ask before running: nobody can click Approve in an unattended
 * run. Reads each action step's tools needing approval (the server answers none for a step with
 * no AI work), asks ONCE for the steps that have unapproved ones, and keeps a persistent hint
 * for the rest. A failure is shown in the dialog and never blocks a save.
 */
export function useAutomationToolApprovals(
  client: CollHiveClient,
  automation: AutomationOut | null,
  enabled = true
): AutomationToolApprovals {
  const [asks, setAsks] = useState<Record<string, StepToolAsksOut>>({});
  const [queue, setQueue] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const latest = useRef(automation);
  latest.current = automation;
  const automationId = automation?.id;

  const refresh = useCallback(
    async (target: AutomationOut, prompt: boolean) => {
      if (!enabled) return;
      latest.current = target;
      const stepIds = (target.steps ?? []).filter((s) => s.role === "action").map((s) => s.id);
      const next: Record<string, StepToolAsksOut> = {};
      let failed = false;
      for (const id of stepIds) {
        try {
          next[id] = await client.getAutomationStepToolApprovals(target.id, id);
        } catch {
          failed = true;
        }
      }
      setAsks(next);
      const pending = stepIds.filter((id) => next[id]?.needs_approval);
      if (prompt && pending.length > 0) {
        setError(null);
        setQueue(pending);
      } else if (prompt && failed) {
        setError("Could not check which tools need your approval.");
      }
    },
    [client, enabled]
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: a read when the automation (or the switch) changes; later reads are the host's, after a save
  useEffect(() => {
    if (latest.current) void refresh(latest.current, false);
  }, [refresh, automationId]);

  const stepId = queue[0];
  const openAsks = stepId ? asks[stepId] : undefined;
  const close = useCallback(() => {
    setError(null);
    setQueue((q) => q.slice(1));
  }, []);
  const approve = useCallback(
    async (tools: { mcp_server_id: string; mcp_tool: string }[]) => {
      if (!stepId) return;
      setBusy(true);
      setError(null);
      try {
        const current = latest.current;
        if (!current) return;
        const updated = await client.setAutomationStepToolApprovals(current.id, stepId, { tools });
        setAsks((prev) => ({ ...prev, [stepId]: updated }));
        setQueue((q) => q.slice(1));
      } catch {
        setError("Could not save the approval. Try again.");
      } finally {
        setBusy(false);
      }
    },
    [client, stepId]
  );
  const openStep = useCallback((id: string) => {
    setError(null);
    setQueue([id]);
  }, []);

  // Labelled by the step's real position in the automation, not its place in the filtered list.
  const hintSteps = Object.entries(asks)
    .filter(([, a]) => a.needs_approval)
    .map(([id]) => ({
      stepId: id,
      title: `Step ${(latest.current?.steps ?? []).findIndex((s) => s.id === id) + 1}`,
    }));

  const toolSteps = Object.entries(asks)
    .filter(([, a]) => a.tools.length > 0)
    .map(([id, a]) => ({
      stepId: id,
      title: `Step ${(latest.current?.steps ?? []).findIndex((s) => s.id === id) + 1}`,
      needs: a.needs_approval,
    }));
  const entryFor = (id: string) => {
    const a = asks[id];
    return a && a.tools.length > 0 ? { needs: a.needs_approval, onOpen: () => openStep(id) } : null;
  };

  return {
    hintSteps,
    toolSteps,
    entryFor,
    open: stepId && openAsks ? { stepId, asks: openAsks } : null,
    busy,
    error,
    refresh,
    openStep,
    close,
    approve,
  };
}
