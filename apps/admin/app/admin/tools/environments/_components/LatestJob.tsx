"use client";

import type { EnvironmentBuildSummary, EnvironmentTestSummary } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { jobDuration, jobOutcome } from "@/lib/environmentJobs";
import { SubHeading } from "./SubHeading";

/**
 * The latest build or test: its outcome, when it was
 * requested, how long it took and its error, with the job's own detail
 * (the build log, the test's checks) as `children`. A job whose read
 * answered 404 (`gone`) shows "Gone" instead of its last-known state.
 */
export function LatestJob({
  title,
  job,
  testId,
  gone = false,
  children,
}: {
  title: string;
  job: EnvironmentBuildSummary | EnvironmentTestSummary;
  testId: string;
  gone?: boolean;
  children?: React.ReactNode;
}) {
  const outcome = gone ? { label: "Gone", variant: "muted" as const } : jobOutcome(job.status);
  const took = jobDuration(job.started_at, job.finished_at);
  return (
    <section className="flex flex-col gap-2" data-testid={testId} data-status={job.status}>
      <div className="flex flex-wrap items-center gap-2">
        <SubHeading>{title}</SubHeading>
        <Pill variant={outcome.variant}>{outcome.label}</Pill>
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Requested{" "}
          <time dateTime={job.created_at} title={new Date(job.created_at).toLocaleString()}>
            {relativeTime(job.created_at)}
          </time>
          {took && ` · took ${took}`}
        </span>
      </div>
      {job.error && (
        <p
          className="whitespace-pre-wrap break-words text-xs"
          style={{ color: "var(--color-error-on-elevated)" }}
        >
          {job.error}
        </p>
      )}
      {children}
    </section>
  );
}
