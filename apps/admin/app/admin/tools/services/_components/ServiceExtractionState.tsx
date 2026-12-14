"use client";

import type { ServiceResponse } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { isStdioMcp, lineOf, versionLabel } from "@/lib/services";
import { GoToLineButton } from "./GoToLineButton";
import { ReadToolsAsMe } from "./ReadToolsAsMe";
import { ServiceToolList } from "./ServiceToolList";

/**
 * What extracting the tools of the newest version came to: still going
 * ("Extracting tools..."), failed with the error text and, when it names a
 * line, a button that selects that line in the code, or succeeded with the
 * tool list. `polling` says that the page stopped re-reading (after about ten
 * minutes) or that a read failed.
 */
export function ServiceExtractionState({
  service,
  onGoToLine,
  polling,
  onRefresh,
}: {
  service: ServiceResponse;
  onGoToLine: (line: number) => void;
  polling: { stopped: boolean; error: string | null; resume: () => void };
  /** Re-read the service (after "Read tools as me" stored the tools). */
  onRefresh?: () => void;
}) {
  const revision = service.latest_revision;
  if (!revision) return null;
  const label = versionLabel(revision.number);
  const active = revision.status === "queued" || revision.status === "running";
  const line = revision.status === "failed" ? lineOf(revision.error) : null;
  return (
    <section
      aria-label="Tools of the newest version"
      data-testid="service-extraction"
      data-status={revision.status}
      className="flex flex-col gap-2"
    >
      <h3 className="text-xs font-semibold" style={{ color: "var(--color-text-secondary)" }}>
        Tools in {label}
      </h3>
      {active && (
        <p
          role="status"
          className="flex items-center gap-2 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          <Loader2 size={13} className="animate-spin" /> Extracting tools…
        </p>
      )}
      {revision.status === "failed" && (
        <div className="flex flex-col gap-1">
          <p
            role="alert"
            data-testid="service-extraction-error"
            className="whitespace-pre-wrap break-words font-mono text-xs"
            style={{ color: "var(--color-error)" }}
          >
            {revision.error ?? "The tools could not be extracted."}
          </p>
          {line !== null && <GoToLineButton line={line} onGo={onGoToLine} />}
          {isStdioMcp(service) && onRefresh && (
            <ReadToolsAsMe service={service} onChanged={onRefresh} />
          )}
        </div>
      )}
      {revision.status === "succeeded" &&
        (service.tools.length > 0 ? (
          <ServiceToolList tools={service.tools} />
        ) : (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            This version declares no tools.
          </p>
        ))}
      {active && polling.stopped && (
        <p className="flex items-center gap-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Stopped checking after a while.
          <Btn variant="ghost" size="sm" onClick={polling.resume}>
            Check again
          </Btn>
        </p>
      )}
      {polling.error && (
        <p className="text-xs" role="status" style={{ color: "var(--color-error)" }}>
          {polling.error}
        </p>
      )}
    </section>
  );
}
