/**
 * The Environments pages' image and test status: badge
 * labels, the job polling bounds and small pure helpers shared by the edit
 * page's "Image and test" card and the list page's Status column.
 *
 * The server owns every status (`image_status`, `test_status` on the
 * environment; `status` on a build or test job). Nothing here derives a
 * status of its own; it only names and colours the server's.
 */
import type {
  EnvironmentBuildSummary,
  EnvironmentTestCheck,
  EnvironmentTestSummary,
  ExecutionEnvironmentResponse,
} from "@collhive/types";
import type { PillVariant } from "@/app/admin/_components/Pill";

export type ImageStatus = ExecutionEnvironmentResponse["image_status"];
export type TestStatus = ExecutionEnvironmentResponse["test_status"];
export type BuildJobStatus = EnvironmentBuildSummary["status"];
export type TestJobStatus = EnvironmentTestSummary["status"];
export type JobStatus = BuildJobStatus | TestJobStatus;
export type JobKind = "build" | "test";

/** How often a queued or running job is re-read. */
export const ENVIRONMENT_JOB_POLL_INTERVAL_MS = 2_000;

/**
 * When the card stops polling one job on its own (then it says so and
 * offers "Check again"). A test is the longer job: it may first wait for
 * its image, which the server bounds by `ENVIRONMENT_BUILD_TIMEOUT_SECONDS`
 * (1800 s) plus up to two `ORCHESTRATOR_JOB_STALE_SECONDS` (180 s) for a
 * dead build to be failed and its successor claimed, then start a sandbox
 * and run one check per tool, each bounded by
 * `ENVIRONMENT_TEST_CHECK_TIMEOUT_SECONDS` (30 s). 40 minutes covers that.
 */
export const ENVIRONMENT_JOB_POLL_MAX_MS = 40 * 60_000;

/** Reads of a job that keeps answering before the cap (no errors, no backoff). */
export const ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS = Math.ceil(
  ENVIRONMENT_JOB_POLL_MAX_MS / ENVIRONMENT_JOB_POLL_INTERVAL_MS
);

/**
 * After consecutive failed reads the next one waits longer: the interval
 * doubled per failure, never more than this.
 */
export const ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS = 30_000;

/** The delay before the next read after *failures* consecutive failed reads. */
export function jobPollDelay(failures: number): number {
  return Math.min(
    ENVIRONMENT_JOB_POLL_INTERVAL_MS * 2 ** failures,
    ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS
  );
}

/** What the card says when a job's read answers 404: polling stops at once. */
export const JOB_GONE_MESSAGE = "This environment or job no longer exists.";

/** How many builds and how many tests the history shows (the server keeps 10 finished of each). */
export const ENVIRONMENT_JOB_HISTORY_LIMIT = 10;

/** Ordering by time, not by string: two servers may format the same instant differently. */
export function isOlder(a: string, b: string): boolean {
  return Date.parse(a) < Date.parse(b);
}

export function isJobActive(status: string): boolean {
  return status === "queued" || status === "running";
}

export interface BadgeSpec {
  label: string;
  variant: PillVariant;
  /** Shown beside the badge (and as its title) when the status needs a reason. */
  explanation?: string;
}

export const IMAGE_STATUS_BADGE: Record<ImageStatus, BadgeSpec> = {
  none: {
    label: "No image",
    variant: "muted",
    explanation: "No image has been built for this definition yet.",
  },
  building: { label: "Image building", variant: "accent-outline" },
  ready: { label: "Image ready", variant: "success" },
  failed: {
    label: "Build failed",
    variant: "error",
    explanation: "The last build of this definition failed.",
  },
  stale: {
    label: "Image out of date",
    variant: "warn",
    explanation: "The base image or packages changed since the last successful build.",
  },
};

export const TEST_STATUS_BADGE: Record<TestStatus, BadgeSpec> = {
  untested: {
    label: "Untested",
    variant: "muted",
    explanation: "No test has finished yet.",
  },
  passed: { label: "Tests passed", variant: "success" },
  failed: {
    label: "Tests failed",
    variant: "error",
    explanation: "The last test found a problem.",
  },
  stale: {
    label: "Test out of date",
    variant: "warn",
    explanation: "The definition changed since the last test.",
  },
};

/**
 * A status this build of the portal does not know (a newer server) is shown
 * as its raw value in a muted pill rather than breaking the page.
 */
function unknownSpec(status: string): BadgeSpec {
  return { label: status, variant: "muted" };
}

export function imageBadge(status: string): BadgeSpec {
  return IMAGE_STATUS_BADGE[status as ImageStatus] ?? unknownSpec(status);
}

export function testBadge(status: string): BadgeSpec {
  return TEST_STATUS_BADGE[status as TestStatus] ?? unknownSpec(status);
}

const JOB_OUTCOME: Record<JobStatus, { label: string; variant: PillVariant }> = {
  queued: { label: "Queued", variant: "muted" },
  running: { label: "Running", variant: "accent-outline" },
  succeeded: { label: "Succeeded", variant: "success" },
  passed: { label: "Passed", variant: "success" },
  failed: { label: "Failed", variant: "error" },
};

export function jobOutcome(status: string): { label: string; variant: PillVariant } {
  return JOB_OUTCOME[status as JobStatus] ?? unknownSpec(status);
}

const JOB_NOUN: Record<JobKind, string> = { build: "Build", test: "Test" };

/**
 * The polite live region's sentence for a job reaching *status* — said
 * once per change, never repeated by a poll that finds nothing new.
 */
export function jobAnnouncement(kind: JobKind, status: string, error?: string | null): string {
  const noun = JOB_NOUN[kind];
  switch (status as JobStatus) {
    case "queued":
      return `${noun} queued.`;
    case "running":
      return `${noun} running.`;
    case "succeeded":
      return `${noun} succeeded.`;
    case "passed":
      return `${noun} passed.`;
    case "failed":
      return error ? `${noun} failed: ${error}` : `${noun} failed.`;
    default:
      return `${noun}: ${status}.`;
  }
}

/** The Build / Test button's label for its job's state. */
export function jobButtonLabel(kind: JobKind, status: JobStatus | null, starting: boolean): string {
  if (starting) return kind === "build" ? "Starting build…" : "Starting test…";
  if (status === "queued") return kind === "build" ? "Build queued…" : "Test queued…";
  if (status === "running") return kind === "build" ? "Building…" : "Testing…";
  return JOB_NOUN[kind];
}

const CHECK_KIND_LABEL: Record<EnvironmentTestCheck["check"], string> = {
  build: "Build",
  sandbox: "Sandbox",
  tool: "Tool",
  exec: "Exec",
  files: "Files",
};

export function checkKindLabel(check: string): string {
  return CHECK_KIND_LABEL[check as EnvironmentTestCheck["check"]] ?? check;
}

/** "45s", "3m 12s", "1h 2m" — or null when the job has not both started and finished. */
export function jobDuration(startedAt?: string | null, finishedAt?: string | null): string | null {
  if (!startedAt || !finishedAt) return null;
  const seconds = Math.max(
    0,
    Math.round((new Date(finishedAt).getTime() - new Date(startedAt).getTime()) / 1000)
  );
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}
