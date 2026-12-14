"use client";

import type { EnvironmentHelperDetail, EnvironmentHelperSummary } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

/**
 * The code of one saved helper (admins see everything
 * and the code is recorded like any `write_file` content). Read on demand
 * from `GET /{id}/helpers/{helper_id}`, shown verbatim in a scrollable
 * `<pre>`.
 */
export function HelperCode({
  environmentId,
  helper,
}: {
  environmentId: string;
  helper: Pick<EnvironmentHelperSummary, "id" | "name">;
}) {
  const client = useClient();
  const [detail, setDetail] = useState<EnvironmentHelperDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setDetail(null);
    setError(null);
    client.admin
      .getEnvironmentHelper(environmentId, helper.id)
      .then((d) => {
        if (!cancelled) setDetail(d);
      })
      .catch((e) => {
        if (!cancelled) setError(apiErrorText(e, "Failed to load the helper"));
      });
    return () => {
      cancelled = true;
    };
  }, [client, environmentId, helper.id]);

  if (error) {
    return (
      <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
        {error}
      </p>
    );
  }
  if (!detail) {
    return (
      <Loader2 size={16} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
    );
  }
  return (
    <pre
      data-testid="helper-code"
      className="max-h-96 overflow-auto p-3 font-mono text-xs"
      style={{
        background: "var(--color-surface-muted, var(--color-surface))",
        border: "1px solid var(--color-border)",
        color: "var(--color-text-primary)",
        whiteSpace: "pre",
      }}
    >
      {detail.content}
    </pre>
  );
}
