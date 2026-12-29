import type { ServiceDaemonReady, WorkspaceDaemonDefinition } from "@collhive/types";

/**
 * A workspace's declared daemons (background processes started with every session's sandbox):
 * the form's draft rows, the client checks and the body sent. The server is authoritative
 * (`backend/schemas/workspace_daemons.py`); the limits here mirror it so a problem shows as the
 * admin types, in the same words.
 */

/** Mirrors `SERVICE_DAEMONS_MAX`. */
export const ENVIRONMENT_MAX_DAEMONS = 4;
const NAME_RE = /^[a-z][a-z0-9-]{0,31}$/;
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
export const DAEMON_MEMORY_MIN = 16;
export const DAEMON_MEMORY_MAX = 8192;
export const DAEMON_PROCESSES_MIN = 1;
export const DAEMON_PROCESSES_MAX = 1024;
export const DAEMON_READY_TIMEOUT_MIN = 1;
export const DAEMON_READY_TIMEOUT_MAX = 600;
export const DEFAULT_DAEMON_MEMORY_MIB = 256;
export const DEFAULT_DAEMON_MAX_PROCESSES = 64;
export const DEFAULT_DAEMON_READY_TIMEOUT = 60;

export type DaemonReadyKind = "none" | "port" | "command";

export interface DaemonDraft {
  key: string;
  name: string;
  /** One argument per line (an argv list, never a shell line). */
  command: string;
  readyKind: DaemonReadyKind;
  readyPort: string;
  /** One argument per line. */
  readyCommand: string;
  readyTimeout: string;
  restart: "on_failure" | "never";
  memory: string;
  processes: string;
  /** `NAME=value`, one per line. */
  env: string;
}

let daemonKeySeq = 0;
export function newDaemon(over: Partial<DaemonDraft> = {}): DaemonDraft {
  daemonKeySeq += 1;
  return {
    key: `daemon-${daemonKeySeq}`,
    name: "",
    command: "",
    readyKind: "none",
    readyPort: "",
    readyCommand: "",
    readyTimeout: String(DEFAULT_DAEMON_READY_TIMEOUT),
    restart: "on_failure",
    memory: String(DEFAULT_DAEMON_MEMORY_MIB),
    processes: String(DEFAULT_DAEMON_MAX_PROCESSES),
    env: "",
    ...over,
  };
}

const lines = (text: string): string[] =>
  text
    .split("\n")
    .map((l) => l.replace(/\r$/, ""))
    .filter((l) => l.trim() !== "");

export function daemonDraftOf(d: WorkspaceDaemonDefinition): DaemonDraft {
  const ready = d.ready ?? null;
  return newDaemon({
    name: d.name,
    command: d.command.join("\n"),
    readyKind: !ready ? "none" : ready.port != null ? "port" : "command",
    readyPort: ready?.port != null ? String(ready.port) : "",
    readyCommand: (ready?.command ?? []).join("\n"),
    readyTimeout: String(ready?.timeout_seconds ?? DEFAULT_DAEMON_READY_TIMEOUT),
    restart: d.restart ?? "on_failure",
    memory: String(d.memory_mib ?? DEFAULT_DAEMON_MEMORY_MIB),
    processes: String(d.max_processes ?? DEFAULT_DAEMON_MAX_PROCESSES),
    env: Object.entries(d.env ?? {})
      .map(([k, v]) => `${k}=${v}`)
      .join("\n"),
  });
}

function envOf(text: string): Record<string, string> | null {
  const pairs = lines(text).map((l) => {
    const at = l.indexOf("=");
    return [at === -1 ? l : l.slice(0, at), at === -1 ? "" : l.slice(at + 1)] as const;
  });
  return pairs.length ? Object.fromEntries(pairs) : null;
}

export function daemonBodyOf(d: DaemonDraft): WorkspaceDaemonDefinition {
  let ready: ServiceDaemonReady | null = null;
  if (d.readyKind === "port") {
    ready = { port: Number(d.readyPort), timeout_seconds: Number(d.readyTimeout) };
  } else if (d.readyKind === "command") {
    ready = { command: lines(d.readyCommand), timeout_seconds: Number(d.readyTimeout) };
  }
  return {
    name: d.name.trim(),
    command: lines(d.command),
    ready,
    restart: d.restart,
    memory_mib: Number(d.memory),
    max_processes: Number(d.processes),
    env: envOf(d.env),
  };
}

const intIn = (raw: string, min: number, max: number): boolean => {
  const n = Number(raw);
  return raw.trim() !== "" && Number.isInteger(n) && n >= min && n <= max;
};

/** The daemons' own mistakes, keyed `daemons[i].<field>` like the server's refusals. */
export function validateDaemons(daemons: DaemonDraft[]): Record<string, string> {
  const errors: Record<string, string> = {};
  if (daemons.length > ENVIRONMENT_MAX_DAEMONS) {
    errors.daemons = `At most ${ENVIRONMENT_MAX_DAEMONS} daemons.`;
  }
  const seen = new Set<string>();
  daemons.forEach((d, i) => {
    const at = `daemons[${i}]`;
    const name = d.name.trim();
    if (!NAME_RE.test(name)) {
      errors[`${at}.name`] =
        "A lower-case letter, then letters, digits or hyphens (up to 32 characters).";
    } else if (seen.has(name)) {
      errors[`${at}.name`] = "Another daemon uses this name.";
    }
    seen.add(name);
    if (lines(d.command).length === 0) errors[`${at}.command`] = "Enter the command.";
    if (d.readyKind === "port" && !intIn(d.readyPort, 1, 65535)) {
      errors[`${at}.ready`] = "A port from 1 to 65535.";
    }
    if (d.readyKind === "command" && lines(d.readyCommand).length === 0) {
      errors[`${at}.ready`] = "Enter the check command.";
    }
    if (
      d.readyKind !== "none" &&
      !intIn(d.readyTimeout, DAEMON_READY_TIMEOUT_MIN, DAEMON_READY_TIMEOUT_MAX)
    ) {
      errors[`${at}.ready`] =
        `The wait is ${DAEMON_READY_TIMEOUT_MIN} to ${DAEMON_READY_TIMEOUT_MAX} seconds.`;
    }
    if (!intIn(d.memory, DAEMON_MEMORY_MIN, DAEMON_MEMORY_MAX)) {
      errors[`${at}.memory_mib`] = `${DAEMON_MEMORY_MIN} to ${DAEMON_MEMORY_MAX} MiB.`;
    }
    if (!intIn(d.processes, DAEMON_PROCESSES_MIN, DAEMON_PROCESSES_MAX)) {
      errors[`${at}.max_processes`] = `${DAEMON_PROCESSES_MIN} to ${DAEMON_PROCESSES_MAX}.`;
    }
    const bad = lines(d.env).find((l) => !ENV_NAME_RE.test(l.split("=", 1)[0]));
    if (bad) errors[`${at}.env`] = `“${bad.split("=", 1)[0]}” is not a valid variable name.`;
  });
  return errors;
}

/** Where a refusal's `field` lands in the form (an index past the rows, or a path the form has no
 * input for, is null). The `ready` parts all land on the one ready line. */
export function daemonFormPathOf(field: string, daemons: DaemonDraft[]): string | null {
  // The size refusals (the daemons' memory or processes leave a sandbox too little) name the card.
  if (field === "daemons" || field.startsWith("daemons.")) return "daemons";
  const m = /^daemons\[(\d+)\](?:\.(.+))?$/.exec(field);
  if (!m || Number(m[1]) >= daemons.length) return null;
  const at = `daemons[${m[1]}]`;
  const rest = m[2] ?? "";
  if (rest.startsWith("ready")) return `${at}.ready`;
  if (rest.startsWith("command")) return `${at}.command`;
  if (rest.startsWith("env")) return `${at}.env`;
  if (["name", "memory_mib", "max_processes"].includes(rest)) return `${at}.${rest}`;
  return at;
}
