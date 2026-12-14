"use client";

import type { AdminFeatures } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";

/**
 * Which optional parts this build offers (`GET /api/admin/system/features`),
 * so Studio shows only those. Null while loading or if the call fails: a
 * caller treats null as "not offered", so a parked option never flashes in.
 */
export function useAdminFeatures(): AdminFeatures | null {
  const client = useClient();
  const [features, setFeatures] = useState<AdminFeatures | null>(null);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getAdminFeatures()
      .then((f) => {
        if (!cancelled) setFeatures(f);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [client]);

  return features;
}
