"use client";

import type { ProcessOut } from "@collhive/types";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { callLabel, yesNo } from "@/lib/platformActivity";
import { ProcessField } from "./ProcessField";

const muted = { color: "var(--color-text-muted)" } as const;

/** One backend or worker process: its pool, slots and the calls it has in flight. */
export function ProcessCard({ process }: { process: ProcessOut }) {
  const calls = [...process.model_calls, ...process.tool_calls];
  return (
    <div
      className="flex flex-col gap-3 p-3"
      data-testid="activity-process"
      style={{ border: "1px solid var(--color-border-dark)" }}
    >
      <div className="flex flex-wrap items-baseline gap-x-3">
        <span className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
          {process.role}
        </span>
        <span className="font-mono text-xs" style={muted}>
          {process.label}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-8 gap-y-2">
        <ProcessField label="Started">{relativeTime(process.started_at)}</ProcessField>
        <ProcessField label="Last updated">{relativeTime(process.updated_at)}</ProcessField>
        <ProcessField label="Pool">
          {process.pool
            ? `${process.pool.checked_out} / ${process.pool.size} · overflow ${process.pool.overflow} / ${process.pool.max_overflow}`
            : "—"}
        </ProcessField>
        <ProcessField label="LISTEN connected">{yesNo(process.listen_connected)}</ProcessField>
        <ProcessField label="Chat slots">
          {process.chat_slots ? `${process.chat_slots.in_use} / ${process.chat_slots.cap}` : "—"}
        </ProcessField>
        <ProcessField label="Connections matched">{process.connections_matched}</ProcessField>
      </div>
      <div className="flex flex-col gap-0.5 text-xs" data-testid="process-calls">
        <span className="text-[11px] uppercase" style={{ ...muted, letterSpacing: "0.04em" }}>
          In flight ({process.model_calls.length} model, {process.tool_calls.length} tool)
        </span>
        {calls.length === 0 ? (
          <span style={muted}>—</span>
        ) : (
          calls.map((c, i) => (
            <span
              // biome-ignore lint/suspicious/noArrayIndexKey: a call has no id; the list is re-read whole every refresh
              key={i}
              className="font-mono"
              style={{ color: "var(--color-text-primary)" }}
            >
              {callLabel(c)}
            </span>
          ))
        )}
      </div>
    </div>
  );
}
