import type {
  SandboxRunnerConflict,
  SandboxRunnerInUse,
  SandboxRunnerResponse,
} from "@collhive/types";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { definitionRefusalOf } from "@/lib/definitions";
import { type SizeField, sizeFieldOf } from "@/lib/sandboxSizes";

/**
 * Pure helpers behind Admin -> System -> Sandbox runners and the "Runs on" choice on the
 * environment and service pages. The server is authoritative; these only word
 * its answers and place its refusals on the form's fields.
 */

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** "3 environments, 2 services", or "Not in use". */
export function inUseText(inUse: Pick<SandboxRunnerInUse, "environments" | "services">): string {
  const parts: string[] = [];
  if (inUse.environments > 0) parts.push(plural(inUse.environments, "environment", "environments"));
  if (inUse.services > 0) parts.push(plural(inUse.services, "service", "services"));
  return parts.length > 0 ? parts.join(", ") : "Not in use";
}

export interface RunnerHealth {
  /** null = never checked. */
  ok: boolean | null;
  text: string;
  /** The exact time of the check, for the hover. */
  title?: string;
}

/** "OK · checked 1 minute ago", the check's error, or "Not checked yet". */
export function runnerHealth(
  r: Pick<SandboxRunnerResponse, "check_ok" | "checked_at" | "check_error">
): RunnerHealth {
  if (r.check_ok === null || r.check_ok === undefined || !r.checked_at) {
    return { ok: null, text: "Not checked yet" };
  }
  const title = new Date(r.checked_at).toLocaleString();
  if (r.check_ok) return { ok: true, text: `OK · checked ${relativeTime(r.checked_at)}`, title };
  return { ok: false, text: r.check_error || "The runner did not answer.", title };
}

export interface RunnerFormErrors {
  name?: string;
  url?: string;
  token?: string;
  ca?: string;
  /** A refused size, under the cell it names. */
  sizes?: Partial<Record<SizeField, string>>;
  general?: string;
}

/** The refusal of a create / edit / token call as errors on the field it names. A taken name
 * (409) lands on the name field. */
export function runnerFormErrors(e: unknown, fallback: string): RunnerFormErrors {
  if (e && typeof e === "object") {
    const { status, detail } = e as { status?: unknown; detail?: unknown };
    if (status === 409 && detail && typeof detail === "object") {
      return { name: "A runner with that name already exists. Choose another name." };
    }
  }
  const refusal = definitionRefusalOf(e);
  if (!refusal) {
    return { general: e instanceof Error && e.message ? e.message : fallback };
  }
  if (refusal.field === "display_name") return { name: refusal.message };
  if (refusal.field === "base_url") return { url: refusal.message };
  if (refusal.field === "tls_ca") return { ca: refusal.message };
  if (refusal.field === "token") return { token: refusal.message };
  const size = sizeFieldOf(refusal.field);
  if (size) return { sizes: { [size]: refusal.message } };
  return { general: refusal.message };
}

/** The structured 409 detail of a refused runner change, or null for any other error. */
export function runnerConflictOf(e: unknown): SandboxRunnerConflict | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 409 || !detail || typeof detail !== "object" || Array.isArray(detail)) return null;
  const d = detail as Partial<SandboxRunnerConflict>;
  if (typeof d.code !== "string" || typeof d.message !== "string") return null;
  return {
    code: d.code,
    message: d.message,
    records: d.records ?? [],
    more: d.more ?? 0,
    live_sessions: d.live_sessions ?? 0,
    unreleased: d.unreleased ?? 0,
    can_force: d.can_force ?? false,
  };
}

/** The confirm text of moving a record to another runner. `keptProcesses` is true for a service
 * that keeps one process per employee. */
export function moveConfirmText(
  recordName: string,
  runnerName: string,
  keptProcesses: boolean
): string {
  const ends = keptProcesses ? "running sessions and kept processes" : "running sessions";
  return `Move ${recordName} to ${runnerName}? Its ${ends} end now, and its image is built again on ${runnerName} before the next call.`;
}
