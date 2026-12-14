"use client";

import type { ModelRefreshEntry } from "@collhive/types";

/** The one-line state of a model in the refresh diff that has no field rows
 *not listed by the provider, a failed lookup, or up to date. */
export function ModelRefreshEntryStatus({ entry }: { entry: ModelRefreshEntry }) {
  if (entry.status === "not_found") {
    return (
      <p style={{ color: "var(--color-warning)" }}>Not found at the provider — left unchanged.</p>
    );
  }
  if (entry.status === "not_checked") {
    return <p style={{ color: "var(--color-text-muted)" }}>{entry.message}</p>;
  }
  if (entry.status === "error") {
    return <p style={{ color: "var(--color-error)" }}>{entry.message}</p>;
  }
  if (entry.status === "up_to_date") {
    return <p style={{ color: "var(--color-text-muted)" }}>Up to date.</p>;
  }
  return null;
}
