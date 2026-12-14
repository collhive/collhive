"use client";

import type { TraceEventResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";

/**
 * The turn's trace, on demand (Event Details links to it). Nothing
 * is fetched until the admin asks; the rows (sequence, event type, actor) come
 * from the audit trace endpoint, each payload behind its own disclosure.
 */
export function EventTrace({ eventId }: { eventId: string }) {
  const client = useClient();
  const [rows, setRows] = useState<TraceEventResponse[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setLoading(true);
    setError(null);
    try {
      setRows(await client.admin.listTraceEvents(eventId));
    } catch {
      setError("Could not load the trace. Try again.");
    } finally {
      setLoading(false);
    }
  }

  if (rows === null) {
    return (
      <div className="flex items-center gap-3">
        <Btn variant="secondary" onClick={load} disabled={loading}>
          {loading ? "Loading…" : "Show trace"}
        </Btn>
        {error && (
          <span role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {error}
          </span>
        )}
      </div>
    );
  }
  if (rows.length === 0) {
    return (
      <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
        No trace was recorded for this turn.
      </p>
    );
  }
  return (
    <ol aria-label="Trace" className="flex flex-col gap-1 text-xs">
      {rows.map((r) => (
        <li key={r.id}>
          <details>
            <summary className="cursor-pointer font-mono">
              {r.sequence}. {r.event_type}{" "}
              <span style={{ color: "var(--color-text-muted)" }}>({r.actor})</span>
            </summary>
            <pre
              className="overflow-x-auto pl-4 leading-relaxed"
              style={{ color: "var(--color-text-secondary)" }}
            >
              {JSON.stringify(r.payload, null, 2)}
            </pre>
          </details>
        </li>
      ))}
    </ol>
  );
}
