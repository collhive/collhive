import type { TraceEventFrame } from "@collhive/types";

const HIDDEN_EVENTS = new Set(["identity_proxied", "response_synthesized"]);

export function useTraceEvents(events: TraceEventFrame[]): TraceEventFrame[] {
  return events.filter((e) => !HIDDEN_EVENTS.has(e.event_type));
}
