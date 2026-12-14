"use client";

import type { ServiceResponse } from "@collhive/types";
import { useCallback } from "react";
import { useJobPolling } from "@/app/admin/tools/environments/_components/useJobPolling";
import { useClient } from "@/lib/client";
import { isJobActive } from "@/lib/environmentJobs";

type PolledJob = { id: string; status: "queued" | "running" | "succeeded" | "failed" };

/** The version or image build that is still going, if any: what keeps the page re-reading. */
function activeJobOf(service: ServiceResponse | null): PolledJob | null {
  if (!service) return null;
  const revision = service.latest_revision;
  if (revision && isJobActive(revision.status)) return revision;
  const build = service.latest_build;
  if (build && isJobActive(build.status)) return build;
  return null;
}

/**
 * Re-reads the service while its newest version is being extracted or its
 * image is being built (one read at a time, backing off on errors, giving up
 * after about ten minutes - `useJobPolling`, the discipline of the
 * environments' image status). Each read replaces the page's service.
 */
export function useServicePolling(
  service: ServiceResponse | null,
  setService: (service: ServiceResponse) => void
) {
  const client = useClient();
  const serviceId = service?.id ?? null;
  const job = activeJobOf(service);

  const fetchJob = useCallback(
    async (jobId: string): Promise<PolledJob> => {
      if (!serviceId) throw new Error("no service");
      const next = await client.admin.getService(serviceId);
      setService(next);
      return activeJobOf(next) ?? { id: jobId, status: "succeeded" };
    },
    [client, serviceId, setService]
  );

  return useJobPolling(job, fetchJob, () => {}, "Could not refresh the service");
}
