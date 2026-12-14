"use client";

import type { AttributionOut } from "@collhive/types";
import { attributionNotice } from "@/lib/platformActivity";

/** One muted line when connections cannot be matched to processes: information, not an error. */
export function AttributionNotice({ attribution }: { attribution: AttributionOut }) {
  if (attribution.available) return null;
  return (
    <p
      className="text-xs"
      data-testid="attribution-notice"
      style={{ color: "var(--color-text-muted)" }}
    >
      {attributionNotice(attribution.reason)}
    </p>
  );
}
