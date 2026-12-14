"use client";

import type { AuditEventResponse } from "@collhive/types";
import { DetailSection } from "./DetailSection";
import { EventTrace } from "./EventTrace";
import { detailSections } from "./eventDetails";

/**
 * The curated body of the Audit Log's "Event Details" panel,
 * replacing the raw JSON: labelled sections (What, Outcome, Models and cost,
 * Links) with every empty field hidden, the turn's trace on demand, and a "Raw"
 * disclosure that keeps the whole object for debugging.
 */
export function EventDetails({ event }: { event: AuditEventResponse }) {
  return (
    <div className="flex flex-col gap-4">
      {detailSections(event).map((section) => (
        <DetailSection key={section.title} section={section} />
      ))}
      <EventTrace eventId={event.id} />
      <details>
        <summary className="cursor-pointer text-xs" style={{ color: "var(--color-text-muted)" }}>
          Raw
        </summary>
        <pre
          className="overflow-x-auto text-xs leading-relaxed"
          style={{ color: "var(--color-text-secondary)", fontFamily: "JetBrains Mono, monospace" }}
        >
          {JSON.stringify(event, null, 2)}
        </pre>
      </details>
    </div>
  );
}
