"use client";

import type { EnvironmentSessionDetail } from "@collhive/types";
import { ChevronLeft, Loader2 } from "lucide-react";
import Link from "next/link";
import { useCallback } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import {
  RUNNING_SANDBOXES_ROUTE,
  SANDBOX_ACTIVITY_GRACE_MS,
  SANDBOX_NOT_FOUND_MESSAGE,
  SANDBOX_VIEW_GONE_MESSAGE,
  SESSION_NOT_FOUND_DETAIL,
  sandboxName,
} from "@/lib/runningSandboxes";
import { SandboxActivity } from "../../_components/SandboxActivity";
import { SandboxDaemons } from "../../_components/SandboxDaemons";
import { SandboxEndedNotice } from "../../_components/SandboxEndedNotice";
import { SandboxFiles } from "../../_components/SandboxFiles";
import { SandboxOverview } from "../../_components/SandboxOverview";
import { SandboxProcesses } from "../../_components/SandboxProcesses";
import { SandboxResources } from "../../_components/SandboxResources";
import { usePolledRead } from "../../_components/usePolledRead";

function statusOf(e: unknown): unknown {
  return e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
}

// The server's 404 for an unknown session says so in `detail`; any other 404
// is a missing route (an older backend). A 422 is an id that is not a UUID
// (the address was typed by hand): not found too.
function isUnavailable(e: unknown): boolean {
  return statusOf(e) === 404 || statusOf(e) === 422;
}

function unavailableMessage(e: unknown): string {
  const detail = e && typeof e === "object" ? (e as { detail?: unknown }).detail : undefined;
  return statusOf(e) === 422 || detail === SESSION_NOT_FOUND_DETAIL
    ? SANDBOX_NOT_FOUND_MESSAGE
    : SANDBOX_VIEW_GONE_MESSAGE;
}

// An ended sandbox's page stops polling once its activity window has passed:
// the read that finds it so is the last one.
function isFinished(detail: EnvironmentSessionDetail): boolean {
  return (
    detail.status === "ended" &&
    !!detail.ended_at &&
    Date.now() > Date.parse(detail.ended_at) + SANDBOX_ACTIVITY_GRACE_MS
  );
}

/**
 * `/admin/tools/environments/sandboxes/[sessionId]` — one sandbox's View page
 *Overview, Activity, Files in and out, and, while it runs,
 * its live Resources and Processes (program names only). The whole page is
 * one read, refreshed every 10 s like the list (`usePolledRead`: one read at
 * a time, back-off to 60 s on errors keeping the last good data; paused while
 * the tab is hidden, with an immediate read when it is visible again; an ended
 * sandbox stops being read once its activity window has passed). When the
 * sandbox ends while the page is open it switches to the ended view (the
 * stored records stay, Resources and Processes go). An unknown id or a
 * missing route stops the polling and says so inline.
 */
export function SandboxViewPageInner({ sessionId }: { sessionId: string }) {
  const client = useClient();
  const fetchDetail = useCallback(
    () => client.admin.getEnvironmentSession(sessionId),
    [client, sessionId]
  );
  const {
    data: detail,
    loading,
    error,
    refresh,
  } = usePolledRead(fetchDetail, {
    isUnavailable,
    unavailableMessage,
    errorFallback: "Failed to load the sandbox",
    isFinished,
    pauseWhenHidden: true,
  });

  useAgentNavigateReload(refresh);

  const back = (
    <Link
      href={RUNNING_SANDBOXES_ROUTE}
      data-agent-id="sandbox-view-back-link"
      className="inline-flex items-center gap-1 self-start text-xs transition-opacity hover:opacity-80"
      style={{ color: "var(--color-text-muted)" }}
    >
      <ChevronLeft size={12} /> Back to Running sandboxes
    </Link>
  );

  if (!detail) {
    return (
      <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
        {back}
        {loading && !error ? (
          <div className="flex flex-1 items-center justify-center">
            <Loader2
              size={24}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
              aria-label="Loading"
            />
          </div>
        ) : (
          <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
      </div>
    );
  }

  const ended = detail.status === "ended";
  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      {back}
      <PageHeader
        title={sandboxName(detail.environment.display_name)}
        description={
          ended
            ? "What this sandbox did and held. The stored records stay after it ends."
            : "What this sandbox is doing now. The page refreshes every 10 seconds."
        }
      />

      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      {ended && <SandboxEndedNotice detail={detail} />}
      <SandboxOverview detail={detail} />
      {!ended && detail.live && <SandboxResources live={detail.live} />}
      {!ended && detail.live && <SandboxDaemons detail={detail} onRestarted={refresh} />}
      {!ended && detail.live && <SandboxProcesses live={detail.live} />}
      <SandboxActivity detail={detail} />
      <SandboxFiles detail={detail} />
    </div>
  );
}
