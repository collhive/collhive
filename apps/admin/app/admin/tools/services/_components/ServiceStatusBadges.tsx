"use client";

import type { ServiceResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { imageBadge } from "@/lib/environmentJobs";

/**
 * The state of a service in one row: enabled or not, whether a saved change
 * waits for Publish (only meaningful once something is published), the image
 * and the draft version's tool extraction. The extraction error is the
 * badge's title.
 */
export function ServiceStatusBadges({ service }: { service: ServiceResponse }) {
  const image = imageBadge(service.image_status);
  const draft = service.latest_revision;
  return (
    <div className="flex flex-wrap items-center gap-1 py-1">
      <Pill variant={service.enabled ? "success" : "error"}>
        {service.enabled ? "Enabled" : "Disabled"}
      </Pill>
      {service.published_revision && service.has_unpublished_changes && (
        <Pill variant="warn">Unpublished changes</Pill>
      )}
      <span
        data-testid="service-image-badge"
        data-status={service.image_status}
        title={image.explanation}
      >
        <Pill variant={image.variant}>{image.label}</Pill>
      </span>
      {draft && (draft.status === "queued" || draft.status === "running") && (
        <span data-testid="service-extraction-badge" data-status={draft.status}>
          <Pill variant="accent-outline">Extracting tools</Pill>
        </span>
      )}
      {draft?.status === "failed" && (
        <span
          data-testid="service-extraction-badge"
          data-status="failed"
          title={draft.error ?? undefined}
        >
          <Pill variant="error">Tools failed</Pill>
        </span>
      )}
    </div>
  );
}
