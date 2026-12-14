"use client";

import type { ServiceBuildResponse, ServiceResponse } from "@collhive/types";
import { Hammer } from "lucide-react";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { BuildLogTail } from "@/app/admin/tools/environments/_components/BuildLogTail";
import { EnvironmentInstalledPackages } from "@/app/admin/tools/environments/_components/EnvironmentInstalledPackages";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { imageBadge, isJobActive, jobOutcome } from "@/lib/environmentJobs";
import { serviceErrorText } from "@/lib/services";

/**
 * The image of the current definition: its state, the latest build (with its
 * error and, for a failed one, the tail of its log), the packages it
 * installed, and **Build image**. A build is queued by a save that changes
 * the image; this button queues one by hand (a build already queued or
 * running is reused, never duplicated).
 */
export function ServiceImageStatus({
  service,
  onChanged,
}: {
  service: ServiceResponse;
  onChanged: () => void;
}) {
  const client = useClient();
  const build = service.latest_build;
  const [detail, setDetail] = useState<ServiceBuildResponse | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const badge = imageBadge(service.image_status);
  const active = build ? isJobActive(build.status) : false;
  const failedId = build?.status === "failed" ? build.id : null;

  useEffect(() => {
    if (!failedId) {
      setDetail(null);
      return;
    }
    let cancelled = false;
    client.admin
      .getServiceBuild(service.id, failedId)
      .then((b) => {
        if (!cancelled) setDetail(b);
      })
      .catch((e) => {
        if (!cancelled) setError(apiErrorText(e, "Failed to load the build log"));
      });
    return () => {
      cancelled = true;
    };
  }, [client, service.id, failedId]);

  async function buildNow() {
    setStarting(true);
    setError(null);
    try {
      await client.admin.buildService(service.id);
      onChanged();
    } catch (e) {
      setError(serviceErrorText(e, "Failed to start the build"));
    } finally {
      setStarting(false);
    }
  }

  return (
    <section aria-label="Image" className="flex flex-col gap-3" data-testid="service-image-status">
      <div className="flex flex-wrap items-center gap-3">
        <span title={badge.explanation} data-status={service.image_status}>
          <Pill variant={badge.variant}>{badge.label}</Pill>
        </span>
        {build && (
          <span
            className="flex items-center gap-2 text-xs"
            style={{ color: "var(--color-text-muted)" }}
          >
            Latest build{" "}
            <Pill variant={jobOutcome(build.status).variant}>{jobOutcome(build.status).label}</Pill>
            {relativeTime(build.finished_at ?? build.created_at)}
          </span>
        )}
        <Btn
          size="sm"
          variant="secondary"
          data-agent-id="btn-build-service-image"
          icon={<Hammer size={13} />}
          disabled={starting || active}
          onClick={() => {
            buildNow().catch(() => {});
          }}
        >
          {active ? "Building…" : "Build image"}
        </Btn>
      </div>
      {badge.explanation && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {badge.explanation}
        </p>
      )}
      {build?.status === "failed" && build.error && (
        <p
          role="alert"
          data-testid="service-build-error"
          className="whitespace-pre-wrap break-words font-mono text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {build.error}
        </p>
      )}
      {detail?.log_tail && <BuildLogTail log={detail.log_tail} />}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <EnvironmentInstalledPackages installed={service.installed} />
    </section>
  );
}
