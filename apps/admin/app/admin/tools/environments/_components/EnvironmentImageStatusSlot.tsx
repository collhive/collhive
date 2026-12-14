"use client";

import type {
  EnvironmentBuildFile,
  EnvironmentBuildSummary,
  EnvironmentTestCheck,
  EnvironmentTestSummary,
  ExecutionEnvironmentResponse,
} from "@collhive/types";
import { ChevronDown, ChevronRight, Hammer, Loader2, PlayCircle } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  ENVIRONMENT_JOB_HISTORY_LIMIT,
  ENVIRONMENT_JOB_POLL_MAX_MS,
  isJobActive,
  isOlder,
  type JobKind,
  jobAnnouncement,
  jobButtonLabel,
} from "@/lib/environmentJobs";
import { countLabel } from "@/lib/executionEnvironments";
import { BuildLogTail } from "./BuildLogTail";
import { EnvironmentBuildFiles } from "./EnvironmentBuildFiles";
import { EnvironmentInstalledPackages } from "./EnvironmentInstalledPackages";
import { EnvironmentJobHistory } from "./EnvironmentJobHistory";
import { EnvironmentStatusBadges } from "./EnvironmentStatusBadges";
import { LatestJob } from "./LatestJob";
import { TestCheckResults } from "./TestCheckResults";
import { useJobPolling } from "./useJobPolling";

type BuildJob = EnvironmentBuildSummary & {
  log_tail?: string | null;
  files?: EnvironmentBuildFile[];
};
type TestJob = EnvironmentTestSummary & { results?: EnvironmentTestCheck[] };
type Jobs = { build: BuildJob | null; test: TestJob | null };
/** One live-region message per kind; `seq` keys its node so identical text is said again. */
type Announcements = Record<JobKind, { text: string; seq: number }>;

const KINDS: JobKind[] = ["build", "test"];
const STOPPED_AFTER_MINUTES = Math.round(ENVIRONMENT_JOB_POLL_MAX_MS / 60_000);

function jobKey(job: { id: string; status: string } | null | undefined): string | null {
  return job ? `${job.id}:${job.status}` : null;
}

function latestOf(e: ExecutionEnvironmentResponse, kind: JobKind) {
  return (kind === "build" ? e.latest_build : e.latest_test) ?? null;
}

/**
 * The edit page's "Image and test" card, on the build and test
 * API. It shows the environment's image badge and test badge, the Build
 * and Test buttons, the latest build (its error and log tail), the latest
 * test (its per-check results) and the last builds and tests.
 *
 * **Start then poll.** Build / Test POST, and the server answers 202 with
 * the active job (a new one, or the one already queued or running). While
 * a job is queued or running its button shows the job's state, is
 * disabled, and `useJobPolling` re-reads the job every 2 s; on a terminal
 * state the card re-reads the environment's badges and the history.
 *
 * **One announcement per change.** Every job read goes through `applyJob`,
 * which remembers the last (job, status) it saw per kind and speaks only
 * when that changes — so a poll that finds nothing new says nothing, and
 * loading the page (or adopting a job a save queued) says nothing. Build
 * and test each have their own polite live region, so close events never
 * overwrite each other; each message is a freshly keyed node, so a second
 * "Build failed." after a rebuild is said again.
 *
 * **No rewinding.** A slower read never undoes a newer one: a finished
 * job is not made active again, an older job never replaces a newer one,
 * and an environment read that started before a later one is dropped.
 * While a test runs the environment is re-read too, so a build the test
 * starts itself shows in the image badge and is polled.
 *
 * The page passes the environment it holds; a save hands a new one, which
 * the card adopts (a save that changes the image queues a build).
 */
export function EnvironmentImageStatusSlot({
  environment,
}: {
  environment: ExecutionEnvironmentResponse;
}) {
  const client = useClient();
  const environmentId = environment.id;
  const historyId = useId();

  const [env, setEnv] = useState(environment);
  const [jobs, setJobs] = useState<Jobs>({
    build: environment.latest_build ?? null,
    test: environment.latest_test ?? null,
  });
  const [history, setHistory] = useState<{
    builds: EnvironmentBuildSummary[];
    tests: EnvironmentTestSummary[];
  } | null>(null);
  const [starting, setStarting] = useState<Record<JobKind, boolean>>({ build: false, test: false });
  const [actionError, setActionError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [announcements, setAnnouncements] = useState<Announcements>({
    build: { text: "", seq: 0 },
    test: { text: "", seq: 0 },
  });
  const [historyOpen, setHistoryOpen] = useState(false);

  // The latest values for the async flows below, which outlive a render.
  const jobsRef = useRef<Jobs>(jobs);
  const lastSeen = useRef<Record<JobKind, string | null>>({
    build: jobKey(environment.latest_build),
    test: jobKey(environment.latest_test),
  });

  // Environment reads are numbered; only the newest one started may land.
  const envReadSeq = useRef(0);
  // The test-driven environment re-read is single-flight: a poll tick that
  // finds one still out skips its own (a hanging read must not stack up).
  const testEnvReadInFlight = useRef(false);

  function announce(kind: JobKind, text: string) {
    setAnnouncements((a) => ({ ...a, [kind]: { text, seq: a[kind].seq + 1 } }));
  }

  function setJob(kind: JobKind, job: BuildJob | TestJob) {
    jobsRef.current = { ...jobsRef.current, [kind]: job };
    setJobs(jobsRef.current);
  }

  function fetchJob(kind: JobKind, id: string): Promise<BuildJob | TestJob> {
    return kind === "build"
      ? client.admin.getExecutionEnvironmentBuild(environmentId, id)
      : client.admin.getExecutionEnvironmentTest(environmentId, id);
  }

  /** Take a read of a job: store it, and announce + refresh when its status changed. */
  function applyJob(kind: JobKind, job: BuildJob | TestJob) {
    const current = jobsRef.current[kind];
    // A slower read of a job that has since finished never rewinds it.
    if (current?.id === job.id && !isJobActive(current.status) && isJobActive(job.status)) return;
    // Nor does a read of an older job replace a newer one.
    if (current && current.id !== job.id && isOlder(job.created_at, current.created_at)) return;
    setJob(kind, job);
    const key = jobKey(job);
    if (lastSeen.current[kind] === key) return;
    lastSeen.current[kind] = key;
    announce(kind, jobAnnouncement(kind, job.status, job.error));
    if (!isJobActive(job.status)) void refreshStatus();
  }

  /** Read one job's detail (the build log, the test's checks) if it is still the card's job. */
  async function loadDetail(kind: JobKind, id: string) {
    try {
      const detail = await fetchJob(kind, id);
      if (jobsRef.current[kind]?.id === detail.id) applyJob(kind, detail);
    } catch (e) {
      setLoadError(apiErrorText(e, `Failed to load the latest ${kind}`));
    }
  }

  /** Adopt the environment's badges and any newer latest job it names. */
  function syncFrom(e: ExecutionEnvironmentResponse, alwaysLoadDetail: boolean) {
    setEnv(e);
    for (const kind of KINDS) {
      const summary = latestOf(e, kind);
      if (!summary) continue;
      const current = jobsRef.current[kind];
      const isNewer =
        !current || (current.id !== summary.id && !isOlder(summary.created_at, current.created_at));
      if (isNewer) {
        lastSeen.current[kind] = jobKey(summary);
        setJob(kind, summary);
      }
      if (isNewer || alwaysLoadDetail) void loadDetail(kind, summary.id);
    }
  }

  async function loadHistory() {
    const [builds, tests] = await Promise.all([
      client.admin.listExecutionEnvironmentBuilds(environmentId),
      client.admin.listExecutionEnvironmentTests(environmentId),
    ]);
    setHistory({ builds, tests });
  }

  /** Re-read the environment; dropped if a later read (or a save) has started since. */
  async function refreshEnvironment() {
    const seq = ++envReadSeq.current;
    const e = await client.admin.getExecutionEnvironment(environmentId);
    if (seq === envReadSeq.current) syncFrom(e, false);
  }

  async function refreshStatus() {
    try {
      await Promise.all([refreshEnvironment(), loadHistory()]);
      setLoadError(null);
    } catch (err) {
      setLoadError(apiErrorText(err, "Failed to load the build and test status"));
    }
  }

  /** A test read: also re-read the environment while the test runs (it may start a build). */
  function applyTest(job: TestJob) {
    applyJob("test", job);
    if (isJobActive(job.status) && !testEnvReadInFlight.current) {
      testEnvReadInFlight.current = true;
      refreshEnvironment()
        .catch(() => {
          // The test's own poll reports read failures; a missed badge refresh is retried next tick.
        })
        .finally(() => {
          testEnvReadInFlight.current = false;
        });
    }
  }

  async function start(kind: JobKind) {
    setStarting((s) => ({ ...s, [kind]: true }));
    setActionError(null);
    try {
      const job =
        kind === "build"
          ? await client.admin.buildExecutionEnvironment(environmentId)
          : await client.admin.testExecutionEnvironment(environmentId);
      applyJob(kind, job);
      void refreshStatus();
    } catch (e) {
      setActionError(apiErrorText(e, `Failed to start the ${kind}`));
    } finally {
      setStarting((s) => ({ ...s, [kind]: false }));
    }
  }

  // The flows above are plain functions over refs; the effect reaches the
  // latest of them through this ref so it runs once per environment the
  // page hands in, not once per render.
  const flows = useRef({ syncFrom, loadHistory });
  flows.current = { syncFrom, loadHistory };

  useEffect(() => {
    // The page's environment (a save) supersedes any read still in flight.
    envReadSeq.current += 1;
    flows.current.syncFrom(environment, true);
    flows.current.loadHistory().catch((e: unknown) => {
      setLoadError(apiErrorText(e, "Failed to load the build and test history"));
    });
  }, [environment]);

  const buildPoll = useJobPolling(
    jobs.build,
    (id) => client.admin.getExecutionEnvironmentBuild(environmentId, id),
    (job) => applyJob("build", job),
    "Couldn't check the build"
  );
  const testPoll = useJobPolling(
    jobs.test,
    (id) => client.admin.getExecutionEnvironmentTest(environmentId, id),
    applyTest,
    "Couldn't check the test"
  );
  const polls = { build: buildPoll, test: testPoll };

  const buttons = KINDS.map((kind) => {
    const job = jobs[kind];
    // A job that answered 404 is gone: its button is free again.
    const active = job !== null && isJobActive(job.status) && !polls[kind].gone;
    const busy = active || starting[kind];
    return (
      <Btn
        key={kind}
        variant="secondary"
        size="sm"
        data-agent-id={`btn-${kind}-environment`}
        disabled={busy}
        aria-busy={busy}
        icon={
          busy ? (
            <Loader2 size={13} className="animate-spin" aria-hidden="true" />
          ) : kind === "build" ? (
            <Hammer size={13} aria-hidden="true" />
          ) : (
            <PlayCircle size={13} aria-hidden="true" />
          )
        }
        onClick={() => start(kind)}
      >
        {jobButtonLabel(kind, active && job ? job.status : null, starting[kind])}
      </Btn>
    );
  });

  const notices = KINDS.flatMap((kind) => {
    const poll = polls[kind];
    const out: React.ReactNode[] = [];
    if (poll.error) {
      out.push(
        <p
          key={`${kind}-error`}
          className="text-xs"
          style={{ color: "var(--color-error-on-elevated)" }}
        >
          {poll.error}
        </p>
      );
    }
    if (poll.stopped && !poll.gone) {
      out.push(
        <p
          key={`${kind}-stopped`}
          data-testid={`environment-${kind}-poll-stopped`}
          className="flex flex-wrap items-center gap-2 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          Stopped checking the {kind} after {STOPPED_AFTER_MINUTES} minutes; it may still be
          running.
          <Btn variant="ghost" size="sm" onClick={poll.resume}>
            Check again
          </Btn>
        </p>
      );
    }
    return out;
  });

  const historyCounts = history
    ? `${countLabel(Math.min(history.builds.length, ENVIRONMENT_JOB_HISTORY_LIMIT), "build", "builds")}, ${countLabel(Math.min(history.tests.length, ENVIRONMENT_JOB_HISTORY_LIMIT), "test", "tests")}`
    : null;

  return (
    <div data-testid="environment-status-slot" data-environment-id={environmentId}>
      <Card header={{ title: "Image and test" }}>
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-start gap-3">
            <EnvironmentStatusBadges
              imageStatus={env.image_status}
              testStatus={env.test_status}
              explain
            />
            <span className="flex-1" />
            <div className="flex items-center gap-2">{buttons}</div>
          </div>

          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Build and Test use the saved definition. Test builds the image first if it needs one,
            then starts a sandbox and checks every tool, exec and the file tools.
          </p>

          {actionError && (
            <p className="text-xs" role="alert" style={{ color: "var(--color-error-on-elevated)" }}>
              {actionError}
            </p>
          )}
          {loadError && (
            <p className="text-xs" style={{ color: "var(--color-error-on-elevated)" }}>
              {loadError}
            </p>
          )}
          {notices}

          {jobs.build && (
            <LatestJob
              title="Latest build"
              job={jobs.build}
              gone={polls.build.gone}
              testId="environment-latest-build"
            >
              {env.using_previous_build && (
                <p
                  className="text-xs"
                  data-testid="environment-previous-image-note"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  The previous image is still in use. New sessions start on the last successful
                  build{env.active_build ? ` (${relativeTime(env.active_build.created_at)})` : ""}{" "}
                  until this one succeeds.
                </p>
              )}
              <EnvironmentBuildFiles files={jobs.build.files} />
              {jobs.build.log_tail ? (
                <BuildLogTail log={jobs.build.log_tail} />
              ) : (
                isJobActive(jobs.build.status) && (
                  <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                    The log appears when the build finishes.
                  </p>
                )
              )}
            </LatestJob>
          )}

          <EnvironmentInstalledPackages installed={env.installed} />

          {jobs.test && (
            <LatestJob
              title="Latest test"
              job={jobs.test}
              gone={polls.test.gone}
              testId="environment-latest-test"
            >
              {jobs.test.results && jobs.test.results.length > 0 && (
                <TestCheckResults results={jobs.test.results} />
              )}
            </LatestJob>
          )}

          {!jobs.build && !jobs.test && (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Nothing has been built or tested yet.
            </p>
          )}

          <div className="flex flex-col gap-2">
            <span>
              <Btn
                variant="ghost"
                size="sm"
                aria-expanded={historyOpen}
                aria-controls={historyId}
                icon={historyOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                onClick={() => setHistoryOpen((o) => !o)}
              >
                {historyOpen ? "Hide history" : "Show history"}
                {historyCounts !== null && ` (${historyCounts})`}
              </Btn>
            </span>
            {historyOpen && (
              <div id={historyId}>
                {history ? (
                  <EnvironmentJobHistory builds={history.builds} tests={history.tests} />
                ) : (
                  <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                    Loading…
                  </p>
                )}
              </div>
            )}
          </div>
        </div>
        {KINDS.map((kind) => (
          <p
            key={kind}
            className="sr-only"
            role="status"
            aria-live="polite"
            data-testid={`environment-${kind}-announcer`}
          >
            <span key={announcements[kind].seq}>{announcements[kind].text}</span>
          </p>
        ))}
      </Card>
    </div>
  );
}
