import type { DefinitionNeeds } from "@collhive/types";

/**
 * Pure helpers behind the sandbox size on a runner, an environment, a service and a definition.
 * The server is authoritative: it checks every size against the runner's
 * maximum and refuses with the numbers. These word sizes, turn the GiB an admin types into the
 * MiB the API stores, and decide which runners to show as too small.
 */

const MIB_PER_GIB = 1024;

/** A service's memory the definition always states: it counts as "a size" only above this. */
export const DEFAULT_SERVICE_MEMORY_MIB = 2048;

export function cpusText(cpus: number): string {
  return cpus === 1 ? "1 CPU" : `${cpus} CPUs`;
}

/** 2048 -> "2 GiB", 1536 -> "1.5 GiB", 1000 -> "1000 MiB" (the server's own wording). */
export function mibText(mib: number): string {
  if (mib >= MIB_PER_GIB && mib % 512 === 0) return `${mib / MIB_PER_GIB} GiB`;
  return `${mib} MiB`;
}

/** MiB as the text of a GiB input: 2048 -> "2", 1536 -> "1.5". */
export function gibInput(mib: number): string {
  return String(mib / MIB_PER_GIB);
}

/** The whole MiB a GiB input holds (any positive number: a stored 3000 MiB shows as
 * "2.9296875" and round-trips; a typed "2.93" rounds to the nearest MiB), or null when it is not
 * a positive number. The input's 0.5 step is only a hint. */
export function mibOfGib(text: string): number | null {
  const t = text.trim();
  if (!/^\d+(\.\d+)?$/.test(t)) return null;
  const mib = Math.round(Number(t) * MIB_PER_GIB);
  return Number.isFinite(mib) && mib > 0 ? mib : null;
}

function wholeOf(text: string): number | null {
  const t = text.trim();
  return /^\d+$/.test(t) ? Number(t) : null;
}

// -- A runner's own sizes ------------------------------------------------------------------

export interface RunnerSizes {
  default_cpus: number;
  default_memory_mib: number;
  default_work_mib: number;
  max_cpus: number;
  max_memory_mib: number;
  max_work_mib: number;
  host_cpus?: number | null;
  host_memory_mib?: number | null;
}

/** "1 CPU · 2 GiB (max 4 CPUs · 8 GiB)": what a record gets, and the most it may ask for. */
export function runnerSizeText(r: RunnerSizes): string {
  return `${cpusText(r.default_cpus)} · ${mibText(r.default_memory_mib)} (max ${cpusText(r.max_cpus)} · ${mibText(r.max_memory_mib)})`;
}

/** The list's compact two lines: "1 CPU · 2 GiB" and "max 4 · 8 GiB". */
export function runnerSizeLines(r: RunnerSizes): [string, string] {
  return [
    `${cpusText(r.default_cpus)} · ${mibText(r.default_memory_mib)}`,
    `max ${r.max_cpus} · ${mibText(r.max_memory_mib)}`,
  ];
}

/** "Host: 16 CPUs · 64 GiB" once the runner's check reported its Docker host's capacity. */
export function hostText(r: Pick<RunnerSizes, "host_cpus" | "host_memory_mib">): string | null {
  if (!r.host_cpus && !r.host_memory_mib) return null;
  const parts: string[] = [];
  if (r.host_cpus) parts.push(cpusText(r.host_cpus));
  if (r.host_memory_mib) {
    parts.push(`${Math.round((r.host_memory_mib / MIB_PER_GIB) * 10) / 10} GiB`);
  }
  return `Host: ${parts.join(" · ")}`;
}

/** The warn note when a typed maximum is more than the host has (null: no warning, or the host
 * is not known yet). The server does not enforce this. */
export function hostWarning(
  host: Pick<RunnerSizes, "host_cpus" | "host_memory_mib">,
  max: { cpus: number | null; memoryMib: number | null }
): string | null {
  const notes: string[] = [];
  if (host.host_cpus && max.cpus !== null && max.cpus > host.host_cpus) {
    notes.push("Docker refuses a sandbox with more CPUs than the host has.");
  }
  if (host.host_memory_mib && max.memoryMib !== null && max.memoryMib > host.host_memory_mib) {
    notes.push("The memory maximum is more than the host has.");
  }
  return notes.length > 0 ? notes.join(" ") : null;
}

export const SIZE_FIELDS = [
  "default_cpus",
  "default_memory_mib",
  "default_work_mib",
  "max_cpus",
  "max_memory_mib",
  "max_work_mib",
] as const;
export type SizeField = (typeof SIZE_FIELDS)[number];

/** The six values as the panel's inputs hold them: CPUs as a number, memory and work space in
 * GiB. */
export type RunnerSizeDraft = Record<SizeField, string>;

/** A new runner starts at today's size (what the server gives one that asks for nothing). */
export const NEW_RUNNER_SIZES: RunnerSizes = {
  default_cpus: 1,
  default_memory_mib: 2048,
  default_work_mib: 1024,
  max_cpus: 1,
  max_memory_mib: 2048,
  max_work_mib: 1024,
};

export function runnerSizeDraftOf(r: RunnerSizes | null): RunnerSizeDraft {
  const s = r ?? NEW_RUNNER_SIZES;
  return {
    default_cpus: String(s.default_cpus),
    default_memory_mib: gibInput(s.default_memory_mib),
    default_work_mib: gibInput(s.default_work_mib),
    max_cpus: String(s.max_cpus),
    max_memory_mib: gibInput(s.max_memory_mib),
    max_work_mib: gibInput(s.max_work_mib),
  };
}

/** The value of one input in the API's unit (CPUs, or MiB), null when it is not readable. */
export function sizeValueOf(field: SizeField, text: string): number | null {
  return field.endsWith("cpus") ? wholeOf(text) : mibOfGib(text);
}

const LABELS: Record<string, string> = {
  cpus: "CPUs",
  memory_mib: "Memory",
  work_mib: "Work space",
};

/** What is wrong with a typed value before it is sent (null: fine). */
export function sizeInputError(field: SizeField, text: string): string | null {
  if (sizeValueOf(field, text) !== null) return null;
  const what = LABELS[field.replace(/^(default|max)_/, "")];
  return field.endsWith("cpus")
    ? `${what}: enter a whole number.`
    : `${what}: enter a number of GiB.`;
}

/** Only the sizes the admin changed, in the API's unit. Nothing else is ever sent, so a save
 * of the name or the address cannot move a size by accident. */
export function runnerSizePatchOf(
  draft: RunnerSizeDraft,
  baseline: RunnerSizeDraft
): Partial<Record<SizeField, number>> {
  const out: Partial<Record<SizeField, number>> = {};
  for (const field of SIZE_FIELDS) {
    if (draft[field] === baseline[field]) continue;
    const value = sizeValueOf(field, draft[field]);
    if (value !== null) out[field] = value;
  }
  return out;
}

/** The errors of the typed values that cannot be read, by field. Only a field the admin changed
 * is judged: a stored value is never blocked. */
export function runnerSizeErrors(
  draft: RunnerSizeDraft,
  baseline: RunnerSizeDraft
): Partial<Record<SizeField, string>> {
  const errors: Partial<Record<SizeField, string>> = {};
  for (const field of SIZE_FIELDS) {
    if (draft[field] === baseline[field]) continue;
    const message = sizeInputError(field, draft[field]);
    if (message) errors[field] = message;
  }
  return errors;
}

/** A refusal's field as one of the six inputs, else null. */
export function sizeFieldOf(field: string | null): SizeField | null {
  return (SIZE_FIELDS as readonly string[]).includes(field ?? "") ? (field as SizeField) : null;
}

// -- A record's size against a runner ------------------------------------------------------

/** What a record asks for (null / absent: the runner's default, which always fits). */
export interface SizeAsk {
  cpus?: number | null;
  memory_mib?: number | null;
  work_mib?: number | null;
}

const TMP_MIB = 256;
const PROGRAM_FLOOR_MIB = 768;

/** The 768 MiB rule (the server's `memory_rule_refusal`): the work space plus /tmp must leave at
 * least 768 MiB of the memory for programs. */
export function memoryRuleBroken(memoryMib: number, workMib: number): boolean {
  return workMib + TMP_MIB > memoryMib - PROGRAM_FLOOR_MIB;
}

/** "too small: max 4 CPUs" when the runner's maximum is below what the record asks for, else
 * null. Names the first dimension that does not fit. */
export function tooSmallReason(
  max: Pick<RunnerSizes, "max_cpus" | "max_memory_mib" | "max_work_mib"> &
    Partial<Pick<RunnerSizes, "default_memory_mib" | "default_work_mib">>,
  ask: SizeAsk | null | undefined
): string | null {
  if (!ask) return null;
  if (ask.cpus != null && ask.cpus > max.max_cpus)
    return `too small: max ${cpusText(max.max_cpus)}`;
  if (ask.memory_mib != null && ask.memory_mib > max.max_memory_mib) {
    return `too small: max ${mibText(max.max_memory_mib)}`;
  }
  if (ask.work_mib != null && ask.work_mib > max.max_work_mib) {
    return `too small: max ${mibText(max.max_work_mib)} of work space`;
  }
  // An environment's own memory or work space meets the runner's default for the other one: the
  // work space and /tmp must still leave 768 MiB (a record asking for neither always fits).
  if ("work_mib" in ask && (ask.memory_mib != null || ask.work_mib != null)) {
    const memory = ask.memory_mib ?? max.default_memory_mib;
    const work = ask.work_mib ?? max.default_work_mib;
    if (memory != null && work != null && memoryRuleBroken(memory, work)) {
      return "too small: the work space would leave under 768 MiB for programs";
    }
  }
  return null;
}

// -- A record's own size (an environment) -----------------------------------------------------

/** The three sizes of an environment as its form holds them: CPUs, and memory and work space in
 * GiB; empty means "the runner's default". */
export interface EnvironmentSizeDraft {
  cpus: string;
  memoryGib: string;
  workGib: string;
}

export function environmentSizeDraftOf(
  env: Pick<SizeAsk, "cpus" | "memory_mib" | "work_mib">
): EnvironmentSizeDraft {
  return {
    cpus: env.cpus == null ? "" : String(env.cpus),
    memoryGib: env.memory_mib == null ? "" : gibInput(env.memory_mib),
    workGib: env.work_mib == null ? "" : gibInput(env.work_mib),
  };
}

export type EnvironmentSizeErrors = Partial<Record<"cpus" | "memory_mib" | "work_mib", string>>;

/** The typed sizes that cannot be read (an empty one is fine). Only a field changed since
 * `baseline` is judged, so a stored value never blocks a save of something else. */
export function environmentSizeErrors(
  draft: EnvironmentSizeDraft,
  baseline: EnvironmentSizeDraft = { cpus: "", memoryGib: "", workGib: "" }
): EnvironmentSizeErrors {
  const errors: EnvironmentSizeErrors = {};
  if (draft.cpus !== baseline.cpus && draft.cpus.trim() !== "" && wholeOf(draft.cpus) === null) {
    errors.cpus = "CPUs: enter a whole number, or leave it empty for the runner's default.";
  }
  if (
    draft.memoryGib !== baseline.memoryGib &&
    draft.memoryGib.trim() !== "" &&
    mibOfGib(draft.memoryGib) === null
  ) {
    errors.memory_mib = "Memory: enter a number of GiB, or leave it empty.";
  }
  if (
    draft.workGib !== baseline.workGib &&
    draft.workGib.trim() !== "" &&
    mibOfGib(draft.workGib) === null
  ) {
    errors.work_mib = "Work space: enter a number of GiB, or leave it empty.";
  }
  return errors;
}

export interface EnvironmentSizeBody {
  cpus?: number | null;
  memory_mib?: number | null;
  work_mib?: number | null;
}

/** The sizes to send: only the ones the admin changed since `baseline` (the draft as stored),
 * a number when set and null when cleared. A form that never touched them sends none. */
export function environmentSizeBodyOf(
  draft: EnvironmentSizeDraft,
  baseline: EnvironmentSizeDraft
): EnvironmentSizeBody {
  const body: EnvironmentSizeBody = {};
  if (draft.cpus !== baseline.cpus) {
    body.cpus = draft.cpus.trim() === "" ? null : wholeOf(draft.cpus);
  }
  if (draft.memoryGib !== baseline.memoryGib) {
    body.memory_mib = draft.memoryGib.trim() === "" ? null : mibOfGib(draft.memoryGib);
  }
  if (draft.workGib !== baseline.workGib) {
    body.work_mib = draft.workGib.trim() === "" ? null : mibOfGib(draft.workGib);
  }
  return body;
}

// -- A definition's size ------------------------------------------------------------------------

/** "Asks for 4 CPUs · 8 GiB · 4 GiB work space", or null when the definition states no size. A
 * service's memory is always stated, so it counts only above the default. */
export function needsSizeText(
  kind: "workspace" | "service",
  needs: Pick<DefinitionNeeds, "cpus" | "memory_mib" | "work_mib">
): string | null {
  const parts: string[] = [];
  if (needs.cpus != null) parts.push(cpusText(needs.cpus));
  const memoryCounts =
    needs.memory_mib != null &&
    (kind === "workspace" || needs.memory_mib > DEFAULT_SERVICE_MEMORY_MIB);
  if (memoryCounts && needs.memory_mib != null) parts.push(mibText(needs.memory_mib));
  if (needs.work_mib != null) parts.push(`${mibText(needs.work_mib)} work space`);
  return parts.length > 0 ? `Asks for ${parts.join(" · ")}` : null;
}

/** The size a definition asks for, to judge runners by (the same rule as `needsSizeText`). */
export function needsAsk(
  kind: "workspace" | "service",
  needs: Pick<DefinitionNeeds, "cpus" | "memory_mib" | "work_mib">
): SizeAsk | null {
  if (needsSizeText(kind, needs) === null) return null;
  // A service has no work space, so the 768 MiB rule is not asked of it.
  return kind === "service"
    ? { cpus: needs.cpus, memory_mib: needs.memory_mib }
    : { cpus: needs.cpus, memory_mib: needs.memory_mib, work_mib: needs.work_mib };
}
