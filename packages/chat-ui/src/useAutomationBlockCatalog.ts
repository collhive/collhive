/**
 * Fetches the shared automation-block library into the two shapes the
 * graph composer needs — `blockById` (the
 * Board's card-title lookup) and `blocksByColumn` (the block picker's four
 * stage groups). One implementation for any composer host that needs the
 * block catalog: today the admin blueprint composer (`apps/admin`); the
 * employee `AutomationsScreen` keeps its own pre-existing, independently
 * fetched-per-kind version unchanged (not touched by this change, to avoid
 * regressing its own heavily-covered fetch/degrade-independently
 * behavior) — a future consolidation is a reasonable follow-up, not a
 * requirement of this hook existing.
 *
 * Each of the five kind-scoped fetches degrades independently (mirrors
 * `AutomationsScreen.loadData`'s own reasoning): a broken/unavailable one
 * drops just that affordance (no webhook trigger option, a role-text
 * card-title fallback, etc.) without breaking the others — `Promise.
 * allSettled`, not `Promise.all`.
 */
import type { AutomationBlockOut } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { type BoardColumnId, groupBlocksByColumn } from "./automationBoardLogic";

/**
 * Narrows the catalogue to what ONE persona can run — an own
 * automation's id, or a persona id for the create flow.
 */
export interface AutomationBlockCatalogScope {
  automation_id?: string;
  persona_id?: string;
}

export interface AutomationBlockCatalogClient {
  listAutomationBlocks: (
    kind?: "action" | "trigger" | "delivery" | "condition" | "for_each",
    scope?: AutomationBlockCatalogScope
  ) => Promise<AutomationBlockOut[]>;
}

export interface UseAutomationBlockCatalogResult {
  loading: boolean;
  /** block_id -> block, merged across every kind fetched. */
  blockById: Map<string, AutomationBlockOut>;
  /** Every fetched block, grouped by the picker's own stage column. */
  blocksByColumn: Record<BoardColumnId, AutomationBlockOut[]>;
  /** The raw action-kind list — the create flow's own "pick an ai_step block" needs this one directly (mirrors `AutomationsScreen`'s own `blocks` state). */
  actionBlocks: AutomationBlockOut[];
  reload: () => void;
}

export function useAutomationBlockCatalog(
  client: AutomationBlockCatalogClient,
  scope?: AutomationBlockCatalogScope
): UseAutomationBlockCatalogResult {
  const automationId = scope?.automation_id;
  const personaId = scope?.persona_id;
  const [loading, setLoading] = useState(true);
  const [all, setAll] = useState<AutomationBlockOut[]>([]);
  const [actionBlocks, setActionBlocks] = useState<AutomationBlockOut[]>([]);

  const load = useCallback(async () => {
    setLoading(true);
    // The scope is passed only when there is one, so an unscoped caller (the
    // admin composer) keeps its exact call shape.
    const sc: AutomationBlockCatalogScope | undefined =
      automationId || personaId
        ? { ...(automationId ? { automation_id: automationId } : { persona_id: personaId }) }
        : undefined;
    const list = (kind: "action" | "trigger" | "delivery" | "condition" | "for_each") =>
      sc ? client.listAutomationBlocks(kind, sc) : client.listAutomationBlocks(kind);
    const [actionResult, triggerResult, conditionResult, deliveryResult, forEachResult] =
      await Promise.allSettled([
        sc ? client.listAutomationBlocks("action", sc) : client.listAutomationBlocks(),
        list("trigger"),
        list("condition"),
        list("delivery"),
        list("for_each"),
      ]);
    const merged: AutomationBlockOut[] = [];
    for (const r of [actionResult, triggerResult, conditionResult, deliveryResult, forEachResult]) {
      if (r.status === "fulfilled") merged.push(...r.value);
    }
    setAll(merged);
    setActionBlocks(actionResult.status === "fulfilled" ? actionResult.value : []);
    setLoading(false);
  }, [client, automationId, personaId]);

  useEffect(() => {
    void load();
  }, [load]);

  const blockById = new Map(all.map((b) => [b.id, b]));
  const blocksByColumn = groupBlocksByColumn(all);

  return { loading, blockById, blocksByColumn, actionBlocks, reload: load };
}
