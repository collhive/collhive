"use client";

import type { EnvironmentBuildSummary, EnvironmentTestSummary } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { ENVIRONMENT_JOB_HISTORY_LIMIT, jobDuration, jobOutcome } from "@/lib/environmentJobs";
import { SubHeading } from "./SubHeading";

type JobSummary = EnvironmentBuildSummary | EnvironmentTestSummary;

const COLUMNS: DataTableColumn<JobSummary>[] = [
  {
    key: "requested",
    header: "Requested",
    render: (job) => (
      <time
        dateTime={job.created_at}
        title={new Date(job.created_at).toLocaleString()}
        className="whitespace-nowrap text-xs"
      >
        {relativeTime(job.created_at)}
      </time>
    ),
  },
  {
    key: "outcome",
    header: "Outcome",
    render: (job) => {
      const outcome = jobOutcome(job.status);
      return <Pill variant={outcome.variant}>{outcome.label}</Pill>;
    },
  },
  {
    key: "duration",
    header: "Took",
    className: "text-xs text-[var(--color-text-secondary)]",
    render: (job) => jobDuration(job.started_at, job.finished_at) ?? "—",
  },
  {
    key: "error",
    header: "Error",
    className: "text-xs text-[var(--color-text-secondary)]",
    render: (job) => <span className="line-clamp-2 break-words">{job.error || "—"}</span>,
  },
];

/**
 * The last `ENVIRONMENT_JOB_HISTORY_LIMIT` builds and tests of an
 * environment, newest first as the server lists them:
 * when each was requested, its outcome, how long it took and its error.
 */
export function EnvironmentJobHistory({
  builds,
  tests,
}: {
  builds: EnvironmentBuildSummary[];
  tests: EnvironmentTestSummary[];
}) {
  const sections = [
    { title: "Builds", label: "Build history", rows: builds, empty: "No builds yet." },
    { title: "Tests", label: "Test history", rows: tests, empty: "No tests yet." },
  ];
  return (
    <div className="flex flex-col gap-4">
      {sections.map((s) => {
        const rows: JobSummary[] = s.rows.slice(0, ENVIRONMENT_JOB_HISTORY_LIMIT);
        return (
          <div key={s.title} className="flex flex-col gap-2">
            <SubHeading>{s.title}</SubHeading>
            <DataTable
              aria-label={s.label}
              columns={COLUMNS}
              rows={rows}
              getRowId={(job) => job.id}
              page={1}
              pageSize={Math.max(rows.length, 1)}
              totalCount={rows.length}
              onPageChange={() => {}}
              hideFooter
              emptyMessage={s.empty}
            />
          </div>
        );
      })}
    </div>
  );
}
