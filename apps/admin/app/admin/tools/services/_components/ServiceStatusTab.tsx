"use client";

import type { ServiceResponse } from "@collhive/types";
import { RefreshCw } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { isRevisionActive, lineOf, serviceErrorText, versionLabel } from "@/lib/services";
import { GoToLineButton } from "./GoToLineButton";
import { ServiceContainersSection } from "./ServiceContainersSection";
import { ServiceDaemonsSection } from "./ServiceDaemonsSection";
import { ServiceImageStatus } from "./ServiceImageStatus";
import { ServiceSessionsSection } from "./ServiceSessionsSection";

/**
 * The Status tab: the image (state, latest build, installed packages, Build
 * image), the newest version (its extraction state and error, with Go to line
 * when the error names one, and Extract tools again), the secrets the code
 * reads that have no value, and the service's live containers (re-read every
 * 10 s, only while this tab is open) with Stop, and the kept-open processes of a service that
 * keeps one per employee with End. A service with daemons also lists them (state, log, Restart).
 */
export function ServiceStatusTab({
  service,
  onChanged,
  onGoToLine,
  onOpenTab,
}: {
  service: ServiceResponse;
  /** Something was queued: the page re-reads the service now. */
  onChanged: () => void;
  onGoToLine: (line: number) => void;
  onOpenTab: (tab: string) => void;
}) {
  const client = useClient();
  const [extracting, setExtracting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const revision = service.latest_revision;
  const missingSecrets = service.missing_secrets ?? [];
  const line = revision?.status === "failed" ? lineOf(revision.error) : null;

  async function extractAgain() {
    setExtracting(true);
    setError(null);
    try {
      await client.admin.requestServiceRevision(service.id);
      onChanged();
    } catch (e) {
      setError(serviceErrorText(e, "Failed to queue the extraction"));
    } finally {
      setExtracting(false);
    }
  }

  return (
    <div className="flex flex-col gap-6">
      <ServiceImageStatus service={service} onChanged={onChanged} />

      <section
        aria-label="Newest version"
        className="flex flex-col gap-2"
        data-testid="service-version-status"
      >
        <h3 className="text-xs font-semibold" style={{ color: "var(--color-text-secondary)" }}>
          Newest version
        </h3>
        {revision ? (
          <>
            <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
              {versionLabel(revision.number)}:{" "}
              {revision.status === "queued" || revision.status === "running"
                ? "extracting tools…"
                : revision.status === "succeeded"
                  ? `tools extracted (${service.tools.length}).`
                  : "extracting the tools failed."}
            </p>
            {revision.status === "failed" && (
              <>
                <p
                  role="alert"
                  className="whitespace-pre-wrap break-words font-mono text-xs"
                  style={{ color: "var(--color-error)" }}
                >
                  {revision.error}
                </p>
                {line !== null && <GoToLineButton line={line} onGo={onGoToLine} />}
              </>
            )}
          </>
        ) : (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            No version yet.
          </p>
        )}
        <div>
          <Btn
            size="sm"
            variant="secondary"
            data-agent-id="btn-extract-tools-again"
            icon={<RefreshCw size={13} />}
            disabled={extracting || isRevisionActive(revision)}
            onClick={() => {
              extractAgain().catch(() => {});
            }}
          >
            Extract tools again
          </Btn>
        </div>
        {error && (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
      </section>

      {missingSecrets.length > 0 && (
        <p
          role="status"
          data-testid="service-missing-secrets"
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          Missing secrets: {missingSecrets.join(", ")}.{" "}
          <Btn variant="ghost" size="sm" onClick={() => onOpenTab("secrets")}>
            Set them on the Secrets tab
          </Btn>
        </p>
      )}

      <ServiceContainersSection
        serviceId={service.id}
        heading="Containers"
        headingLevel={3}
        description="Warm containers of this service. A container ends on its own when it has been idle too long or reaches its maximum lifetime; Stop ends it at once."
      />

      <ServiceDaemonsSection serviceId={service.id} serviceName={service.display_name} />

      <ServiceSessionsSection service={service} />
    </div>
  );
}
