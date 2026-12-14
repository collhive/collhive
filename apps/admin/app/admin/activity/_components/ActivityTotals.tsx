"use client";

import type { TotalsOut } from "@collhive/types";
import { secondsLabel } from "@/lib/platformActivity";
import { ActivityStat } from "./ActivityStat";

/** The totals strip: plain numbers, no thresholds and no warning colours. */
export function ActivityTotals({ totals }: { totals: TotalsOut }) {
  return (
    <div
      className="flex flex-wrap gap-x-8 gap-y-3"
      data-testid="activity-totals"
      style={{
        border: "1px solid var(--color-border-dark)",
        padding: "12px 16px",
      }}
    >
      <ActivityStat
        label="Connections"
        value={`${totals.connections_in_use} / ${totals.max_connections}`}
        testId="total-connections"
      />
      <ActivityStat
        label="Turns running"
        value={String(totals.turns_running)}
        testId="total-running"
      />
      <ActivityStat
        label="Turns queued"
        value={String(totals.turns_queued)}
        testId="total-queued"
      />
      <ActivityStat
        label="Turns paused"
        value={String(totals.turns_paused)}
        testId="total-paused"
      />
      <ActivityStat
        label="Model calls"
        value={String(totals.model_calls)}
        testId="total-model-calls"
      />
      <ActivityStat
        label="Tool calls"
        value={String(totals.tool_calls)}
        testId="total-tool-calls"
      />
      <ActivityStat
        label="Oldest queued wait"
        value={secondsLabel(totals.oldest_queue_wait_seconds)}
        testId="total-oldest-wait"
      />
    </div>
  );
}
