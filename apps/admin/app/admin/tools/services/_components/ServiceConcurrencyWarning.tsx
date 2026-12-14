"use client";

import type { ServiceResponse } from "@collhive/types";
import { TriangleAlert } from "lucide-react";
import { memoryNeededMib, SERVICE_MEMORY_MAX_MIB } from "@/lib/services";

/**
 * A service saved before the per-call memory floor may be set to
 * more concurrent calls than its container's memory can carry. Nothing breaks:
 * the runner caps it at the allowed count and the rest wait for a free slot.
 * This says so, and what to do. Static text, so not an alert. Nothing is shown
 * for a service within the limit.
 */
export function ServiceConcurrencyWarning({ service }: { service: ServiceResponse }) {
  const allowed = service.max_concurrent_calls_allowed;
  if (allowed === undefined || service.max_concurrent_calls <= allowed) return null;
  const needed = memoryNeededMib(service.max_concurrent_calls);
  return (
    <p
      data-testid="service-concurrency-warning"
      className="flex items-start gap-1.5 border px-3 py-2 text-xs md:col-span-2"
      style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
    >
      <TriangleAlert
        size={13}
        className="mt-px shrink-0"
        style={{ color: "var(--color-warning)" }}
      />
      <span>
        This service is set to {service.max_concurrent_calls} concurrent calls, but its{" "}
        {service.memory_mib} MiB of memory carries {allowed}: calls beyond {allowed} wait for a free
        slot, and each may use about {service.call_memory_mib} MiB. Lower the number to {allowed} or
        fewer
        {needed <= SERVICE_MEMORY_MAX_MIB ? `, or raise the memory to ${needed} MiB or more` : ""}.
      </span>
    </p>
  );
}
