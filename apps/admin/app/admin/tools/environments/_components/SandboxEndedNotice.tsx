"use client";

import type { EnvironmentSessionDetail } from "@collhive/types";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { endedReasonLabel, timeLabel } from "@/lib/runningSandboxes";

/**
 * "This sandbox has ended": shown at the top of the View page
 * of an ended sandbox, also when it ended while the page was open. Says when
 * and why; the Overview, Activity and Files below stay (stored records), and
 * the Resources and Processes sections are gone.
 */
export function SandboxEndedNotice({ detail }: { detail: EnvironmentSessionDetail }) {
  return (
    <div
      role="status"
      data-testid="sandbox-ended-notice"
      className="rounded-none p-4 text-sm"
      style={{
        border: "1px solid var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        color: "var(--color-text-primary)",
      }}
    >
      <p className="font-semibold">This sandbox has ended</p>
      <p className="mt-1 text-xs" style={{ color: "var(--color-text-secondary)" }}>
        {detail.ended_at ? (
          <>
            Ended <span title={timeLabel(detail.ended_at)}>{relativeTime(detail.ended_at)}</span>.{" "}
          </>
        ) : null}
        {endedReasonLabel(detail.ended_reason)}.
      </p>
    </div>
  );
}
