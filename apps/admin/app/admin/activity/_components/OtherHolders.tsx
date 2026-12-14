"use client";

import type { OtherHolderOut } from "@collhive/types";

/** Work that is not a chat turn but holds connections or runs calls: automation runs, requests, the system. */
export function OtherHolders({ holders }: { holders: OtherHolderOut[] }) {
  if (holders.length === 0) return null;
  return (
    <section className="flex flex-col gap-2" data-testid="activity-other-holders">
      <h2 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
        Other holders
      </h2>
      <ul className="flex flex-col gap-1 text-xs">
        {holders.map((h) => (
          <li
            key={`${h.kind}-${h.label}-${h.run_id ?? ""}`}
            className="font-mono"
            data-testid="other-holder"
            style={{ color: "var(--color-text-primary)" }}
          >
            {h.kind} · {h.label} — {h.connections} connections · {h.model_calls} model calls ·{" "}
            {h.tool_calls} tool calls
          </li>
        ))}
      </ul>
    </section>
  );
}
