"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { ServiceResponse, ServiceRevisionSummary, ServiceToolResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";
import { daemonChanges } from "@/lib/serviceDaemons";
import {
  hasToolChanges,
  isRollback,
  serviceErrorText,
  toolChanges,
  versionLabel,
} from "@/lib/services";

/** The Publish confirm's text. */
export function publishDescription(
  service: Pick<ServiceResponse, "published_revision">,
  number: number,
  rollback: boolean
): string {
  if (rollback) {
    return `Roll back to version ${number}? Every new call from employees moves back to it. A call already running finishes on the version it started with. You can publish a newer version again at any time.`;
  }
  if (!service.published_revision) {
    return `Publish version ${number}? Employees can call this service's tools from then on. You can roll back by publishing an older version.`;
  }
  return `Publish version ${number}? Every new call from employees moves to it. A call already running finishes on the version it started with. You can roll back by publishing an older version.`;
}

/**
 * Publish a version, or roll back to an older one - a plain yes/no
 * `ConfirmModal` (no typed input). Below the question it lists the tool
 * changes against what employees have now: tools added, removed or changed,
 * read from the version's tools and the published version's, and the daemon
 * changes (daemons travel with the version). The target's tools come from
 * `tools` when the caller has them (the draft's), else from the version itself.
 */
export function PublishRevisionModal({
  service,
  revision,
  tools,
  onClose,
  onPublished,
}: {
  service: ServiceResponse;
  revision: Pick<ServiceRevisionSummary, "id" | "number">;
  /** The tools of *revision*, when the caller already has them. */
  tools?: ServiceToolResponse[];
  onClose: () => void;
  onPublished: (service: ServiceResponse) => void;
}) {
  const client = useClient();
  const rollback = isRollback(service, revision);
  const published = service.published_revision;
  const [comparison, setComparison] = useState<
    | { state: "loading" }
    | { state: "failed" }
    | { state: "ready"; lines: string[]; none: boolean; daemonLines: string[] }
  >({ state: "loading" });

  // biome-ignore lint/correctness/useExhaustiveDependencies: compared once when the confirm opens
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [targetRevision, currentRevision] = await Promise.all([
          // With the draft's tools in hand the version is read only for its daemons: a failed
          // read leaves them out of the comparison, not the tools.
          tools
            ? client.admin.getServiceRevision(service.id, revision.id).catch(() => null)
            : client.admin.getServiceRevision(service.id, revision.id),
          published ? client.admin.getServiceRevision(service.id, published.id) : null,
        ]);
        const target: ServiceToolResponse[] = tools ?? targetRevision?.tools ?? [];
        const current: ServiceToolResponse[] = currentRevision?.tools ?? [];
        if (cancelled) return;
        const daemons = daemonChanges(targetRevision?.daemons, currentRevision?.daemons);
        const daemonLines: string[] = [];
        if (daemons.added.length) daemonLines.push(`Added: ${daemons.added.join(", ")}`);
        if (daemons.removed.length) daemonLines.push(`Removed: ${daemons.removed.join(", ")}`);
        if (daemons.changed.length) daemonLines.push(`Changed: ${daemons.changed.join(", ")}`);
        const changes = toolChanges(target, current);
        const lines: string[] = [];
        if (changes.added.length) lines.push(`Added: ${changes.added.join(", ")}`);
        if (changes.removed.length) lines.push(`Removed: ${changes.removed.join(", ")}`);
        if (changes.changed.length) lines.push(`Changed: ${changes.changed.join(", ")}`);
        setComparison({
          state: "ready",
          lines,
          none: !hasToolChanges(changes),
          daemonLines,
        });
      } catch {
        if (!cancelled) setComparison({ state: "failed" });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const { busy, error, confirm } = useConfirmAction(
    () => client.admin.publishServiceRevision(service.id, revision.id),
    {
      onSuccess: onPublished,
      fallbackMessage: "Failed to publish",
      mapError: (e) => serviceErrorText(e, "Failed to publish"),
    }
  );

  const verb = rollback ? "Roll back" : "Publish";
  return (
    <ConfirmModal
      title={
        rollback
          ? `Roll back to ${versionLabel(revision.number)}`
          : `Publish ${versionLabel(revision.number)}`
      }
      description={publishDescription(service, revision.number, rollback)}
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel={verb}
      busyLabel={rollback ? "Rolling back…" : "Publishing…"}
      busy={busy}
      maxWidth={460}
      showCloseButton
    >
      <div
        data-testid="publish-tool-changes"
        className="flex flex-col gap-1 text-xs"
        style={{ color: "var(--color-text-secondary)" }}
      >
        <span className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
          Tool changes
        </span>
        {comparison.state === "loading" && <span>Comparing the tools…</span>}
        {comparison.state === "failed" && <span>The tools could not be compared.</span>}
        {comparison.state === "ready" && comparison.none && (
          <span>
            {published
              ? `Same tools as version ${published.number}.`
              : "The tools of this version are all new to employees."}
          </span>
        )}
        {comparison.state === "ready" &&
          comparison.lines.map((line) => (
            <span key={line} className="font-mono">
              {line}
            </span>
          ))}
      </div>
      {comparison.state === "ready" && comparison.daemonLines.length > 0 && (
        <div
          data-testid="publish-daemon-changes"
          className="mt-2 flex flex-col gap-1 text-xs"
          style={{ color: "var(--color-text-secondary)" }}
        >
          <span className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
            Daemon changes
          </span>
          {comparison.daemonLines.map((line) => (
            <span key={line} className="font-mono">
              {line}
            </span>
          ))}
          <span>Daemons are shared by every employee; new calls get a container with them.</span>
        </div>
      )}
      {error && (
        <p
          className="mt-2 text-xs"
          role="alert"
          data-testid="publish-error"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
