import type {
  ServiceCreate,
  ServicePatch,
  ServiceRefusal,
  ServiceResponse,
  ServiceRevisionSummary,
  ServiceToolResponse,
  ServiceTryResponse,
} from "@collhive/types";
import { apiErrorText } from "@/lib/apiErrorText";
import {
  DEFAULT_ENVIRONMENT_BASE_IMAGE,
  ENVIRONMENT_MAX_NPM_PACKAGES,
  ENVIRONMENT_MAX_PACKAGES,
  ENVIRONMENT_MAX_PIP_PACKAGES,
  newPackage,
  nextKey,
  type PackageDraft,
} from "@/lib/executionEnvironments";

/**
 * Pure helpers behind the admin Services pages: the form
 * drafts and their bodies, client validation, the placement of a server
 * refusal, the starter code, the Try it argument skeleton and the small
 * wording tables. The server is authoritative (`backend/environments/
 * service_validation.py`, run by `backend/services/tool_services.py`); the
 * rules here mirror it so the admin sees a problem as they type.
 */

// -- The ONE client copy of the server's bounds and patterns. ------------------
// Source: `backend/constants.py` (`DEFAULT_SERVICE_*`, `SERVICE_*_MIN/_MAX`,
// `SERVICE_SECRET_*`, `SERVICE_TRY_ARGUMENTS_MAX_BYTES`). Change them there
// first, then here.

export const DEFAULT_SERVICE_BASE_IMAGE = DEFAULT_ENVIRONMENT_BASE_IMAGE;
export const SERVICE_SOURCE_MAX_BYTES = 256 * 1024;

export const DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS = 60;
export const SERVICE_CALL_TIMEOUT_MIN_SECONDS = 1;
export const SERVICE_CALL_TIMEOUT_MAX_SECONDS = 600;

export const DEFAULT_SERVICE_MAX_CONCURRENT_CALLS = 5;
export const SERVICE_MAX_CONCURRENT_CALLS_MIN = 1;
/** The wire range. What a save may actually set is lower: `service.max_concurrent_calls_allowed`
 * (each call needs `SERVICE_CALL_MEMORY_FLOOR_MIB` of the container's memory). */
export const SERVICE_MAX_CONCURRENT_CALLS_MAX = 64;
export const SERVICE_CALL_MEMORY_FLOOR_MIB = 320;
/** The container's `/tmp` and `/dev/shm` (128 + 32 MiB): taken off the memory before it is shared. */
export const SERVICE_TMPFS_MIB = 160;
export const DEFAULT_SERVICE_MEMORY_MIB = 2048;
export const SERVICE_MEMORY_MIN_MIB = 1024;
export const SERVICE_MEMORY_MAX_MIB = 16384;
/** Threads (and processes) one call may hold; a headless browser needs about 130. */
export const DEFAULT_SERVICE_CALL_NPROC = 64;
export const SERVICE_CALL_NPROC_MIN = 64;
export const SERVICE_CALL_NPROC_MAX = 512;
/** The persistent data folder's size limit (MB). */
export const DEFAULT_SERVICE_STORAGE_MB = 512;
export const SERVICE_STORAGE_MB_MIN = 16;
export const SERVICE_STORAGE_MB_MAX = 10240;
/** A live view's limits: pictures per second and the size of one picture (bytes). */
export const DEFAULT_STREAM_MAX_FPS = 10;
export const STREAM_MAX_FPS_MIN = 1;
export const STREAM_MAX_FPS_MAX = 30;
export const DEFAULT_STREAM_MAX_FRAME_BYTES = 524288;
export const STREAM_MAX_FRAME_BYTES_MIN = 16384;
export const STREAM_MAX_FRAME_BYTES_MAX = 2097152;

/** What each of `calls` concurrent calls may use in a container of `memoryMib` (the server's
 * `service_call_memory_bytes`). */
export function callMemoryMib(memoryMib: number, calls: number): number {
  return Math.max(0, Math.floor((memoryMib - SERVICE_TMPFS_MIB) / Math.max(1, calls)));
}

/** The most concurrent calls `memoryMib` carries (`service_max_concurrent_calls_allowed`). */
export function maxCallsForMemory(memoryMib: number): number {
  return Math.max(
    0,
    Math.min(
      SERVICE_MAX_CONCURRENT_CALLS_MAX,
      Math.floor((memoryMib - SERVICE_TMPFS_MIB) / SERVICE_CALL_MEMORY_FLOOR_MIB)
    )
  );
}

/** The memory that gives each of `calls` concurrent calls the floor. */
export function memoryNeededMib(calls: number): number {
  return SERVICE_TMPFS_MIB + calls * SERVICE_CALL_MEMORY_FLOOR_MIB;
}

export const DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS = 900;
export const SERVICE_IDLE_TIMEOUT_MIN_SECONDS = 60;
export const SERVICE_IDLE_TIMEOUT_MAX_SECONDS = 86400;

export const DEFAULT_SERVICE_MAX_LIFETIME_SECONDS = 7200;
export const SERVICE_MAX_LIFETIME_MIN_SECONDS = 300;
export const SERVICE_MAX_LIFETIME_MAX_SECONDS = 86400;

// The process lifecycle. `per_conversation` is room in the design.
export const DEFAULT_SERVICE_SESSION_IDLE_SECONDS = 600;
export const SERVICE_SESSION_IDLE_MIN_SECONDS = 60;
export const SERVICE_SESSION_IDLE_MAX_SECONDS = 86400;
export const DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS = 3600;
export const SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS = 300;
export const SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS = 86400;
export const DEFAULT_SERVICE_MAX_WARM_SESSIONS = 5;
export const SERVICE_MAX_WARM_SESSIONS_MIN = 1;
export const SERVICE_MAX_WARM_SESSIONS_MAX = 64;

export type ServiceLifecycle = NonNullable<ServiceResponse["lifecycle"]>;

export const LIFECYCLE_OPTIONS: readonly { value: ServiceLifecycle; label: string }[] = [
  { value: "per_call", label: "Fresh process per call" },
  { value: "per_user", label: "Keep a process per employee" },
];

/** A secret's name: upper-case letters, digits and underscores, starting with a letter. */
export const SECRET_NAME_PATTERN = "[A-Z][A-Z0-9_]{0,63}";
export const SECRET_NAME_RE = new RegExp(`^${SECRET_NAME_PATTERN}$`);
export const SERVICE_SECRETS_MAX = 50;
export const SERVICE_SECRET_VALUE_MAX_BYTES = 8 * 1024;
export const SERVICE_TRY_ARGUMENTS_MAX_BYTES = 64 * 1024;
/** The most a service tool can read in one call (`SERVICE_CALL_FILES_MAX_BYTES`). */
export const SERVICE_FILES_MAX_BYTES = 16 * 1024 * 1024;

/** How often the service page re-reads an active version or build (ms), up to this long in all. */
export const SERVICE_POLL_MAX_MS = 10 * 60_000;
/** How often the Status tab re-reads the service's containers (ms). */
export const SERVICE_CONTAINER_POLL_MS = 10_000;

export type ServiceRuntime = ServiceResponse["runtime"];

export const RUNTIME_OPTIONS: readonly { value: ServiceRuntime; label: string }[] = [
  { value: "python", label: "Python" },
  { value: "node", label: "Node.js" },
  { value: "stdio_mcp", label: "Existing MCP server (stdio)" },
];

/** The short name of a runtime, for a pill. */
export function runtimeLabel(runtime: string): string {
  if (runtime === "stdio_mcp") return "MCP server";
  return RUNTIME_OPTIONS.find((o) => o.value === runtime)?.label ?? runtime;
}

/** A service that runs an existing stdio MCP server: its source is a launch spec, not code. */
export function isStdioMcp(service: Pick<ServiceResponse, "runtime">): boolean {
  return service.runtime === "stdio_mcp";
}

/** "v3". */
export function versionLabel(number: number): string {
  return `v${number}`;
}

// -- Starter code ----------------------------------------------------------------

const PYTHON_STARTER = `from collhive import tool, ToolError


@tool(read_only=True)
def greet(context, name: str = "world") -> dict:
    """Say hello to someone.

    Args:
        name: Who to greet.
    """
    # context.user is the employee who is calling: .id, .email, .display_name
    context.log(f"greeting {name} for {context.user.email}")
    # A secret you set on the Secrets tab: context.secrets["API_KEY"]
    if not name.strip():
        raise ToolError("name must not be blank")
    return {"message": f"Hello, {name}!", "asked_by": context.user.display_name}
`;

const NODE_STARTER = `import { tool, ToolError } from "collhive";

export const greet = tool(
  {
    description: "Say hello to someone.",
    readOnly: true,
    parameters: {
      name: { type: "string", description: "Who to greet.", default: "world" },
    },
  },
  async (context, { name }) => {
    // context.user is the employee who is calling: id, email, display_name
    context.log(\`greeting \${name} for \${context.user.email}\`);
    // A secret you set on the Secrets tab: context.secrets.API_KEY
    if (!name.trim()) throw new ToolError("name must not be blank");
    return { message: \`Hello, \${name}!\`, asked_by: context.user.display_name };
  }
);
`;

/** A working example launch spec: the published `mcp-server-time`, which needs no credential. */
const STDIO_MCP_STARTER = `package: "mcp-server-time==2026.10.28"
command: ["mcp-server-time"]
`;

export const STARTER_SOURCE: Record<ServiceRuntime, string> = {
  python: PYTHON_STARTER,
  node: NODE_STARTER,
  stdio_mcp: STDIO_MCP_STARTER,
};

// -- Errors, by field -------------------------------------------------------------

/** Inline errors keyed by the server's field names (`network_allowlist[2]`,
 * `call_timeout_seconds`); a refusal that names no field is under `_form`. */
export type ServiceErrors = Record<string, string>;
export const FORM_ERROR_KEY = "_form";

const REFUSAL_CODES: readonly ServiceRefusal["code"][] = [
  "display_name_blank",
  "display_name_invalid",
  "source_invalid",
  "runtime_invalid",
  "runtime_immutable",
  "source_too_large",
  "base_image_invalid",
  "package_name_invalid",
  "package_duplicate",
  "too_many_packages",
  "pip_package_invalid",
  "pip_package_duplicate",
  "too_many_pip_packages",
  "npm_package_invalid",
  "npm_package_duplicate",
  "too_many_npm_packages",
  "pip_packages_need_python",
  "npm_packages_need_node",
  "network_allowlist_invalid",
  "too_many_network_allowlist_entries",
  "call_timeout_out_of_range",
  "max_concurrent_calls_out_of_range",
  "max_concurrent_calls_too_high",
  "memory_out_of_range",
  "call_nproc_out_of_range",
  "storage_size_out_of_range",
  "idle_timeout_out_of_range",
  "max_lifetime_out_of_range",
  "idle_exceeds_lifetime",
  "lifecycle_invalid",
  "lifecycle_not_supported",
  "session_idle_out_of_range",
  "session_max_lifetime_out_of_range",
  "session_idle_exceeds_lifetime",
  "max_warm_sessions_out_of_range",
  "max_warm_sessions_too_high",
  "auth_type_unsupported",
  "shared_credential_unsupported",
  "oauth_authorize_url_required",
  "oauth_token_url_required",
  "oauth_client_id_required",
  "oauth_url_invalid",
  "oauth_https_required",
  "oauth_client_secret_required",
  "revision_not_succeeded",
  "arguments_too_large",
  "file_invalid",
  "files_too_large",
  "secret_name_invalid",
  "secret_value_required",
  "secret_value_invalid",
  "secret_value_too_large",
  "too_many_secrets",
  "launch_spec_invalid",
  "launch_package_required",
  "launch_package_not_pinned",
  "launch_package_invalid",
  "launch_package_multiple",
  "launch_command_required",
  "launch_command_shell",
  "launch_command_runner",
  "launch_command_program_invalid",
  "launch_command_placeholder",
  "launch_template_invalid",
  "launch_env_invalid",
  "launch_env_reserved",
  "launch_config_file_invalid",
  "package_lists_derived",
  "tool_settings_unsupported",
  "tool_not_found",
  "tool_flags_conflict",
  "tool_description_invalid",
  "tools_not_readable",
  "read_tools_published",
  "allowlist_with_network_none",
  "allowlist_required",
  "allowlist_with_public_web",
  "public_web_with_credential",
  "stream_max_fps_out_of_range",
  "stream_max_frame_bytes_out_of_range",
  "live_view_unsupported",
  "stream_daemons_unsafe",
];

/** A size against its runner: raised by the runner service, so not one of
 * the generated codes. */
const SIZE_REFUSAL_CODES: readonly string[] = [
  "size_exceeds_runner",
  "size_out_of_range",
  "work_space_too_large",
];

/** The structured refusal a 422 carries, or null for anything else. Recognised by
 * shape and code, never by text; the server's `message` is the text shown. */
export function refusalOf(e: unknown): ServiceRefusal | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const { code, field, message } = detail as { code?: unknown; field?: unknown; message?: unknown };
  if (typeof code !== "string") return null;
  if (!(REFUSAL_CODES as readonly string[]).includes(code) && !SIZE_REFUSAL_CODES.includes(code)) {
    return null;
  }
  if (typeof message !== "string" || !message) return null;
  if (field !== undefined && field !== null && typeof field !== "string") return null;
  return { code: code as ServiceRefusal["code"], field: field ?? null, message };
}

/** A 422 refusal as field errors: under its `field`, else under `_form`. */
export function serviceRefusalOf(e: unknown): ServiceErrors | null {
  const refusal = refusalOf(e);
  if (!refusal) return null;
  return { [refusal.field ?? FORM_ERROR_KEY]: refusal.message };
}

/** Any other 422: FastAPI's list-shaped one, or an object `detail` not recognised above. */
export function isUnreadable422(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 422 && detail !== null && typeof detail === "object";
}

/** The sentence to show for any failed write: the refusal's message, else the server's `detail`. */
export function serviceErrorText(e: unknown, fallback: string): string {
  const refusal = refusalOf(e);
  if (refusal) return refusal.message;
  if (isUnreadable422(e)) return SERVICE_VALIDATION_TEXT;
  return apiErrorText(e, fallback);
}

export const SERVICE_VALIDATION_TEXT =
  "The server could not accept this change. Check the fields and try again.";

/** The index in a field like `network_allowlist[2]` or `packages[0]`. */
export function fieldIndex(field: string, name: string): number | null {
  const m = new RegExp(`^${name}\\[(\\d+)\\]$`).exec(field);
  return m ? Number(m[1]) : null;
}

// -- Integers ---------------------------------------------------------------------

/** A whole number from an input's text, else null. */
export function intOf(text: string): number | null {
  const t = text.trim();
  return /^-?\d+$/.test(t) ? Number(t) : null;
}

function rangeError(text: string, label: string, min: number, max: number): string | undefined {
  const n = intOf(text);
  if (n === null || n < min || n > max)
    return `${label} must be a whole number from ${min} to ${max}.`;
  return undefined;
}

/** "12.4 MB" / "512 KB" / "0 B": the bytes of a data folder as an admin reads them. */
export function storageBytesText(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

/** "measured 3 min ago" - the age of the runner's last measurement. */
export function measuredAgoText(measuredAt: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.floor((now - new Date(measuredAt).getTime()) / 60000));
  if (minutes < 1) return "measured just now";
  if (minutes < 60) return `measured ${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `measured ${hours} h ago` : `measured ${Math.floor(hours / 24)} d ago`;
}

/** The share of the limit in use, 0..100 (a folder over its limit shows full). */
export function storageUsedPercent(usedBytes: number, sizeMb: number): number {
  if (sizeMb <= 0) return 100;
  return Math.min(100, Math.round((usedBytes / (sizeMb * 1024 * 1024)) * 100));
}

// -- New service ------------------------------------------------------------------

export interface NewServiceDraft {
  displayName: string;
  runtime: ServiceRuntime;
  source: string;
}

export function emptyNewService(): NewServiceDraft {
  return { displayName: "", runtime: "python", source: STARTER_SOURCE.python };
}

export function validateNewService(draft: NewServiceDraft): ServiceErrors {
  const errors: ServiceErrors = {};
  if (!draft.displayName.trim()) errors.display_name = "Give the service a name.";
  if (new TextEncoder().encode(draft.source).length > SERVICE_SOURCE_MAX_BYTES) {
    errors.source = `The code is at most ${SERVICE_SOURCE_MAX_BYTES / 1024} KiB.`;
  }
  return errors;
}

export function newServiceBodyOf(draft: NewServiceDraft): ServiceCreate {
  return {
    display_name: draft.displayName.trim(),
    runtime: draft.runtime,
    source: draft.source,
  };
}

// -- Settings tab -----------------------------------------------------------------

export interface ServiceSettingsDraft {
  displayName: string;
  enabled: boolean;
  callTimeout: string;
  maxConcurrent: string;
  memory: string;
  /** Empty means the runner's default. */
  cpus: string;
  callNproc: string;
  storageEnabled: boolean;
  storageSize: string;
  idleTimeout: string;
  maxLifetime: string;
  lifecycle: ServiceLifecycle;
  sessionIdle: string;
  sessionLifetime: string;
  maxWarm: string;
  streamMaxFps: string;
  streamMaxFrameBytes: string;
  streamDaemonSafe: boolean;
}

export function serviceSettingsDraftOf(s: ServiceResponse): ServiceSettingsDraft {
  return {
    displayName: s.display_name,
    enabled: s.enabled,
    callTimeout: String(s.call_timeout_seconds),
    maxConcurrent: String(s.max_concurrent_calls),
    memory: String(s.memory_mib ?? DEFAULT_SERVICE_MEMORY_MIB),
    cpus: s.cpus == null ? "" : String(s.cpus),
    callNproc: String(s.call_nproc ?? DEFAULT_SERVICE_CALL_NPROC),
    storageEnabled: s.storage_enabled ?? false,
    storageSize: String(s.storage_size_mb ?? DEFAULT_SERVICE_STORAGE_MB),
    idleTimeout: String(s.idle_timeout_seconds),
    maxLifetime: String(s.max_lifetime_seconds),
    lifecycle: s.lifecycle ?? "per_call",
    sessionIdle: String(s.session_idle_seconds ?? DEFAULT_SERVICE_SESSION_IDLE_SECONDS),
    sessionLifetime: String(
      s.session_max_lifetime_seconds ?? DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS
    ),
    maxWarm: String(s.max_warm_sessions ?? DEFAULT_SERVICE_MAX_WARM_SESSIONS),
    streamMaxFps: String(s.stream_max_fps ?? DEFAULT_STREAM_MAX_FPS),
    streamMaxFrameBytes: String(s.stream_max_frame_bytes ?? DEFAULT_STREAM_MAX_FRAME_BYTES),
    streamDaemonSafe: s.stream_daemon_safe ?? false,
  };
}

export function validateServiceSettings(draft: ServiceSettingsDraft): ServiceErrors {
  const errors: ServiceErrors = {};
  if (!draft.displayName.trim()) errors.display_name = "Give the service a name.";
  const timeout = rangeError(
    draft.callTimeout,
    "The call timeout (seconds)",
    SERVICE_CALL_TIMEOUT_MIN_SECONDS,
    SERVICE_CALL_TIMEOUT_MAX_SECONDS
  );
  if (timeout) errors.call_timeout_seconds = timeout;
  const concurrent = rangeError(
    draft.maxConcurrent,
    "The concurrent calls",
    SERVICE_MAX_CONCURRENT_CALLS_MIN,
    SERVICE_MAX_CONCURRENT_CALLS_MAX
  );
  if (concurrent) errors.max_concurrent_calls = concurrent;
  const memory = rangeError(
    draft.memory,
    "The memory (MiB)",
    SERVICE_MEMORY_MIN_MIB,
    SERVICE_MEMORY_MAX_MIB
  );
  if (memory) errors.memory_mib = memory;
  if (draft.cpus.trim() !== "" && intOf(draft.cpus) === null) {
    errors.cpus = "CPUs: enter a whole number, or leave it empty for the runner's default.";
  }
  const callNproc = rangeError(
    draft.callNproc,
    "The threads per call",
    SERVICE_CALL_NPROC_MIN,
    SERVICE_CALL_NPROC_MAX
  );
  if (callNproc) errors.call_nproc = callNproc;
  const storageSize = rangeError(
    draft.storageSize,
    "The size (MB)",
    SERVICE_STORAGE_MB_MIN,
    SERVICE_STORAGE_MB_MAX
  );
  if (storageSize) errors.storage_size_mb = storageSize;
  const idle = rangeError(
    draft.idleTimeout,
    "The idle timeout (seconds)",
    SERVICE_IDLE_TIMEOUT_MIN_SECONDS,
    SERVICE_IDLE_TIMEOUT_MAX_SECONDS
  );
  if (idle) errors.idle_timeout_seconds = idle;
  const lifetime = rangeError(
    draft.maxLifetime,
    "The maximum lifetime (seconds)",
    SERVICE_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_MAX_LIFETIME_MAX_SECONDS
  );
  if (lifetime) errors.max_lifetime_seconds = lifetime;
  const i = intOf(draft.idleTimeout);
  const l = intOf(draft.maxLifetime);
  if (!idle && !lifetime && i !== null && l !== null && i > l) {
    errors.idle_timeout_seconds = "The idle timeout must not be longer than the maximum lifetime.";
  }
  const sessionIdle = rangeError(
    draft.sessionIdle,
    "The idle time of a kept process (seconds)",
    SERVICE_SESSION_IDLE_MIN_SECONDS,
    SERVICE_SESSION_IDLE_MAX_SECONDS
  );
  if (sessionIdle) errors.session_idle_seconds = sessionIdle;
  const sessionLifetime = rangeError(
    draft.sessionLifetime,
    "The lifetime of a kept process (seconds)",
    SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS
  );
  if (sessionLifetime) errors.session_max_lifetime_seconds = sessionLifetime;
  const si = intOf(draft.sessionIdle);
  const sl = intOf(draft.sessionLifetime);
  if (!sessionIdle && !sessionLifetime && si !== null && sl !== null && si > sl) {
    errors.session_idle_seconds =
      "The idle time of a kept process must not be longer than its lifetime.";
  }
  const warm = rangeError(
    draft.maxWarm,
    "The kept processes",
    SERVICE_MAX_WARM_SESSIONS_MIN,
    SERVICE_MAX_WARM_SESSIONS_MAX
  );
  const streamFps = rangeError(
    draft.streamMaxFps,
    "The pictures per second",
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FPS_MAX
  );
  if (streamFps) errors.stream_max_fps = streamFps;
  const streamBytes = rangeError(
    draft.streamMaxFrameBytes,
    "The picture size (bytes)",
    STREAM_MAX_FRAME_BYTES_MIN,
    STREAM_MAX_FRAME_BYTES_MAX
  );
  if (streamBytes) errors.stream_max_frame_bytes = streamBytes;
  if (warm) errors.max_warm_sessions = warm;
  else if (draft.lifecycle === "per_user") {
    // Each kept process holds a call's share of the memory (the server judges the save).
    const memoryMib = intOf(draft.memory);
    const count = intOf(draft.maxWarm);
    if (memoryMib !== null && count !== null && count > maxCallsForMemory(memoryMib)) {
      errors.max_warm_sessions = `${memoryMib} MiB carry at most ${maxCallsForMemory(memoryMib)} kept processes (each needs ${SERVICE_CALL_MEMORY_FLOOR_MIB} MiB).`;
    }
  }
  return errors;
}

/** Only the settings that differ from the stored service. */
export function serviceSettingsPatchOf(
  draft: ServiceSettingsDraft,
  stored: ServiceResponse
): ServicePatch {
  const patch: ServicePatch = {};
  if (draft.displayName.trim() !== stored.display_name)
    patch.display_name = draft.displayName.trim();
  if (draft.enabled !== stored.enabled) patch.enabled = draft.enabled;
  const timeout = intOf(draft.callTimeout);
  if (timeout !== null && timeout !== stored.call_timeout_seconds) {
    patch.call_timeout_seconds = timeout;
  }
  const concurrent = intOf(draft.maxConcurrent);
  if (concurrent !== null && concurrent !== stored.max_concurrent_calls) {
    patch.max_concurrent_calls = concurrent;
  }
  const memory = intOf(draft.memory);
  if (memory !== null && memory !== (stored.memory_mib ?? DEFAULT_SERVICE_MEMORY_MIB)) {
    patch.memory_mib = memory;
  }
  // CPUs: only when changed; cleared is null (the runner's default).
  if (draft.cpus !== (stored.cpus == null ? "" : String(stored.cpus))) {
    patch.cpus = draft.cpus.trim() === "" ? null : intOf(draft.cpus);
  }
  const callNproc = intOf(draft.callNproc);
  if (callNproc !== null && callNproc !== (stored.call_nproc ?? DEFAULT_SERVICE_CALL_NPROC)) {
    patch.call_nproc = callNproc;
  }
  if (draft.storageEnabled !== (stored.storage_enabled ?? false)) {
    patch.storage_enabled = draft.storageEnabled;
  }
  const storageSize = intOf(draft.storageSize);
  if (
    storageSize !== null &&
    storageSize !== (stored.storage_size_mb ?? DEFAULT_SERVICE_STORAGE_MB)
  ) {
    patch.storage_size_mb = storageSize;
  }
  const idle = intOf(draft.idleTimeout);
  if (idle !== null && idle !== stored.idle_timeout_seconds) patch.idle_timeout_seconds = idle;
  const lifetime = intOf(draft.maxLifetime);
  if (lifetime !== null && lifetime !== stored.max_lifetime_seconds) {
    patch.max_lifetime_seconds = lifetime;
  }
  if (draft.lifecycle !== (stored.lifecycle ?? "per_call")) patch.lifecycle = draft.lifecycle;
  const sessionIdle = intOf(draft.sessionIdle);
  if (sessionIdle !== null && sessionIdle !== stored.session_idle_seconds) {
    patch.session_idle_seconds = sessionIdle;
  }
  const sessionLifetime = intOf(draft.sessionLifetime);
  if (sessionLifetime !== null && sessionLifetime !== stored.session_max_lifetime_seconds) {
    patch.session_max_lifetime_seconds = sessionLifetime;
  }
  const maxWarm = intOf(draft.maxWarm);
  if (maxWarm !== null && maxWarm !== stored.max_warm_sessions) patch.max_warm_sessions = maxWarm;
  const streamFps = intOf(draft.streamMaxFps);
  if (streamFps !== null && streamFps !== (stored.stream_max_fps ?? DEFAULT_STREAM_MAX_FPS)) {
    patch.stream_max_fps = streamFps;
  }
  const streamBytes = intOf(draft.streamMaxFrameBytes);
  if (
    streamBytes !== null &&
    streamBytes !== (stored.stream_max_frame_bytes ?? DEFAULT_STREAM_MAX_FRAME_BYTES)
  ) {
    patch.stream_max_frame_bytes = streamBytes;
  }
  if (draft.streamDaemonSafe !== (stored.stream_daemon_safe ?? false)) {
    patch.stream_daemon_safe = draft.streamDaemonSafe;
  }
  return patch;
}

// -- Packages tab -----------------------------------------------------------------

export interface ServicePackagesDraft {
  baseImage: string;
  packages: PackageDraft[];
  /** The pip list of a Python service or the npm list of a Node.js one. */
  specs: PackageDraft[];
  allowInstallScripts: boolean;
}

function draftsOf(values: string[]): PackageDraft[] {
  return values.map((v) => ({ key: nextKey("package"), value: v }));
}

export function servicePackagesDraftOf(s: ServiceResponse): ServicePackagesDraft {
  return {
    baseImage: s.base_image,
    packages: draftsOf(s.packages),
    // A stdio MCP service names its one package in the launch spec: no list to edit.
    specs: draftsOf(
      s.runtime === "stdio_mcp" ? [] : s.runtime === "python" ? s.pip_packages : s.npm_packages
    ),
    allowInstallScripts: s.allow_install_scripts,
  };
}

export function emptyPackageRow(): PackageDraft {
  return newPackage();
}

function valuesOf(rows: PackageDraft[]): string[] {
  return rows.map((r) => r.value.trim()).filter((v) => v !== "");
}

export function validateServicePackages(
  draft: ServicePackagesDraft,
  runtime: ServiceRuntime
): ServiceErrors {
  const errors: ServiceErrors = {};
  if (!draft.baseImage.trim()) errors.base_image = "Enter a base image.";
  if (valuesOf(draft.packages).length > ENVIRONMENT_MAX_PACKAGES) {
    errors.packages = `At most ${ENVIRONMENT_MAX_PACKAGES} packages.`;
  }
  if (runtime === "stdio_mcp") return errors;
  const max = runtime === "python" ? ENVIRONMENT_MAX_PIP_PACKAGES : ENVIRONMENT_MAX_NPM_PACKAGES;
  if (valuesOf(draft.specs).length > max) {
    errors[runtime === "python" ? "pip_packages" : "npm_packages"] = `At most ${max} packages.`;
  }
  return errors;
}

/** Only the fields that differ; blank rows are left out of the lists. */
export function servicePackagesPatchOf(
  draft: ServicePackagesDraft,
  stored: ServiceResponse
): ServicePatch {
  const patch: ServicePatch = {};
  if (draft.baseImage.trim() !== stored.base_image) patch.base_image = draft.baseImage.trim();
  const same = (a: string[], b: string[]) => a.length === b.length && a.every((v, i) => v === b[i]);
  const packages = valuesOf(draft.packages);
  if (!same(packages, stored.packages)) patch.packages = packages;
  const specs = valuesOf(draft.specs);
  if (stored.runtime === "stdio_mcp") {
    // The package lists are derived from the launch spec on the server: never sent.
  } else if (stored.runtime === "python") {
    if (!same(specs, stored.pip_packages)) patch.pip_packages = specs;
  } else if (!same(specs, stored.npm_packages)) {
    patch.npm_packages = specs;
  }
  if (draft.allowInstallScripts !== stored.allow_install_scripts) {
    patch.allow_install_scripts = draft.allowInstallScripts;
  }
  return patch;
}

/** Whether a packages patch changes what the image is built from (a build is queued). */
export function changesImage(patch: ServicePatch): boolean {
  return (
    patch.base_image !== undefined ||
    patch.packages !== undefined ||
    patch.pip_packages !== undefined ||
    patch.npm_packages !== undefined ||
    patch.allow_install_scripts !== undefined
  );
}

// -- Network tab ------------------------------------------------------------------

export interface AllowlistEntry {
  /** The 1-based line of the textarea the entry is on. */
  line: number;
  entry: string;
}

/** The entries of the textarea: one per non-blank line, trimmed, with their line numbers. */
export function networkEntries(text: string): AllowlistEntry[] {
  const out: AllowlistEntry[] = [];
  text.split(/\r?\n/).forEach((raw, i) => {
    const entry = raw.trim();
    if (entry) out.push({ line: i + 1, entry });
  });
  return out;
}

export function networkTextOf(list: string[]): string {
  return list.join("\n");
}

/** The server's `network_allowlist[i]` refusal as a sentence naming the textarea's line. */
export function networkLineError(e: unknown, text: string): string | null {
  const refusal = refusalOf(e);
  if (!refusal) return null;
  const field = refusal.field ?? "";
  const index = fieldIndex(field, "network_allowlist");
  if (index !== null) {
    const line = networkEntries(text)[index]?.line;
    return line ? `Line ${line}: ${refusal.message}` : refusal.message;
  }
  return field === "network_allowlist" ? refusal.message : null;
}

// -- Auth tab ---------------------------------------------------------------------

export type ServiceAuthMode = "none" | "static_api_key" | "oauth";
export type CredentialScheme = "bearer" | "basic" | "header";

export interface ServiceAuthDraft {
  mode: ServiceAuthMode;
  scheme: CredentialScheme;
  header: string;
  authorizeUrl: string;
  tokenUrl: string;
  clientId: string;
  /** Write-only; blank keeps the stored one. */
  clientSecret: string;
  /** One scope per line. */
  scopes: string;
}

export const DEFAULT_CREDENTIAL_HEADER = "Authorization";

export function authModeOf(value: string | null | undefined): ServiceAuthMode {
  return value === "static_api_key" || value === "oauth" ? value : "none";
}

export function serviceAuthDraftOf(s: ServiceResponse): ServiceAuthDraft {
  const scheme = s.credential_scheme;
  return {
    mode: authModeOf(s.auth_type),
    scheme: scheme === "basic" || scheme === "header" ? scheme : "bearer",
    // The header name is only meaningful (and only stored) for the custom-header scheme.
    header: scheme === "header" ? s.credential_header || "" : "",
    authorizeUrl: s.oauth_authorize_url ?? "",
    tokenUrl: s.oauth_token_url ?? "",
    clientId: s.oauth_client_id ?? "",
    clientSecret: "",
    scopes: (s.oauth_scopes ?? []).join("\n"),
  };
}

export function scopesOf(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function validateServiceAuth(
  draft: ServiceAuthDraft,
  stored: ServiceResponse
): ServiceErrors {
  const errors: ServiceErrors = {};
  if (draft.mode === "static_api_key" && draft.scheme === "header" && !draft.header.trim()) {
    errors.credential_header = "Enter the header name.";
  }
  if (draft.mode === "oauth") {
    if (!draft.authorizeUrl.trim()) errors.oauth_authorize_url = "Enter the authorize URL.";
    if (!draft.tokenUrl.trim()) errors.oauth_token_url = "Enter the token URL.";
    if (!draft.clientId.trim()) errors.oauth_client_id = "Enter the client ID.";
    if (!draft.clientSecret && !stored.has_oauth_client_secret) {
      errors.oauth_client_secret = "Enter the client secret.";
    }
  }
  return errors;
}

export function serviceAuthPatchOf(draft: ServiceAuthDraft): ServicePatch {
  if (draft.mode === "none") return { auth_type: "none" };
  if (draft.mode === "static_api_key") {
    return {
      auth_type: "static_api_key",
      credential_scope: "per_user",
      credential_scheme: draft.scheme,
      credential_header:
        draft.scheme === "header" ? draft.header.trim() : DEFAULT_CREDENTIAL_HEADER,
    };
  }
  return {
    auth_type: "oauth",
    oauth_authorize_url: draft.authorizeUrl.trim(),
    oauth_token_url: draft.tokenUrl.trim(),
    oauth_client_id: draft.clientId.trim(),
    oauth_scopes: scopesOf(draft.scopes),
    ...(draft.clientSecret ? { oauth_client_secret: draft.clientSecret } : {}),
  };
}

/** Whether saving this auth draft removes the credentials employees stored. */
export function authChangeRemovesCredentials(
  draft: ServiceAuthDraft,
  stored: ServiceResponse
): boolean {
  const mode = authModeOf(stored.auth_type);
  if (mode === "none") return false;
  if (draft.mode !== mode) return true;
  if (mode === "oauth") {
    return (
      draft.authorizeUrl.trim() !== (stored.oauth_authorize_url ?? "") ||
      draft.tokenUrl.trim() !== (stored.oauth_token_url ?? "") ||
      draft.clientId.trim() !== (stored.oauth_client_id ?? "") ||
      draft.clientSecret !== "" ||
      scopesOf(draft.scopes).slice().sort().join(" ") !==
        (stored.oauth_scopes ?? []).slice().sort().join(" ")
    );
  }
  return false;
}

// -- Versions, publishing -----------------------------------------------------------

export function isRevisionActive(r: Pick<ServiceRevisionSummary, "status"> | null | undefined) {
  return r?.status === "queued" || r?.status === "running";
}

/** The number the next saved version gets, when known. */
export function nextVersionNumber(s: ServiceResponse): number | null {
  return s.latest_revision ? s.latest_revision.number + 1 : null;
}

export interface PublishCheck {
  ok: boolean;
  /** Why not, when it is not ok. */
  reason?: string;
}

/** Whether *revision* (default the draft) can be published now. */
export function publishCheck(
  s: ServiceResponse,
  revision: ServiceRevisionSummary | null = s.draft_revision ?? null
): PublishCheck {
  if (!revision) return { ok: false, reason: "There is no version to publish yet." };
  if (s.published_revision?.id === revision.id) {
    return { ok: false, reason: `Version ${revision.number} is already published.` };
  }
  if (revision.status === "queued" || revision.status === "running") {
    return { ok: false, reason: "The tools of this version are still being extracted." };
  }
  if (revision.status === "failed") {
    return { ok: false, reason: "This version failed, so it cannot be published." };
  }
  return { ok: true };
}

/** Publish a version newer than the published one, or roll back to an older one. */
export function isRollback(s: ServiceResponse, revision: Pick<ServiceRevisionSummary, "number">) {
  return s.published_revision != null && revision.number < s.published_revision.number;
}

export interface ToolChanges {
  added: string[];
  removed: string[];
  changed: string[];
}

export function toolChanges(
  next: readonly ServiceToolResponse[],
  published: readonly ServiceToolResponse[]
): ToolChanges {
  const before = new Map(published.map((t) => [t.name, t]));
  const after = new Map(next.map((t) => [t.name, t]));
  const added = [...after.keys()].filter((n) => !before.has(n));
  const removed = [...before.keys()].filter((n) => !after.has(n));
  const changed = [...after.keys()].filter((n) => {
    const b = before.get(n);
    const a = after.get(n);
    return b && a && JSON.stringify(b) !== JSON.stringify(a);
  });
  return { added, removed, changed };
}

export function hasToolChanges(c: ToolChanges): boolean {
  return c.added.length + c.removed.length + c.changed.length > 0;
}

// -- Error lines ------------------------------------------------------------------

/** The line an extraction or build error names: "(line 14)". */
export function lineOf(errorText: string | null | undefined): number | null {
  if (!errorText) return null;
  // The last one: a message may quote an earlier "(line N)" of its own text.
  const all = [...errorText.matchAll(/\(line (\d+)\)/g)];
  const m = all[all.length - 1];
  if (!m) return null;
  const n = Number(m[1]);
  return n >= 1 ? n : null;
}

/** The [start, end) character offsets of 1-based *line* in *source*, or null past the end. */
export function lineRange(source: string, line: number): [number, number] | null {
  if (line < 1) return null;
  let start = 0;
  for (let i = 1; i < line; i++) {
    const nl = source.indexOf("\n", start);
    if (nl === -1) return null;
    start = nl + 1;
  }
  const nl = source.indexOf("\n", start);
  return [start, nl === -1 ? source.length : nl];
}

// -- Diff ----------------------------------------------------------------------------

export type DiffLineKind = "add" | "del" | "hunk" | "meta" | "context";

export function diffLineKind(line: string): DiffLineKind {
  if (line.startsWith("+++") || line.startsWith("---")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "context";
}

// -- Try it --------------------------------------------------------------------------

export type TryOutcome = ServiceTryResponse["outcome"];

/** The outcome in plain words. */
export const OUTCOME_TEXT: Record<TryOutcome, string> = {
  ok: "The tool ran and returned a result.",
  tool_error: "The tool refused the call with an error. The model would see this message.",
  credential_rejected: "The system the tool calls rejected your credential.",
  crash: "The tool crashed.",
  result_too_large: "The tool returned more than CollHive will pass on.",
  timeout: "The call took longer than the call timeout and was stopped.",
  output_limit: "The tool wrote more output than allowed and was stopped.",
  sandbox_destroyed: "The sandbox was stopped while the call ran.",
  start_failed: "The sandbox could not be started.",
  busy: "The service is at its limit of concurrent calls. Try again in a moment.",
  refused: "The call was refused before it ran.",
  files_refused: "The tool ran, but a file it sent broke a limit and was not returned.",
  failed: "The call failed.",
  not_runnable: "This version cannot be run.",
  needs_credential: "Connect your own account to run this service.",
  needs_oauth: "Connect your own account to run this service.",
};

export function outcomeText(outcome: string): string {
  return OUTCOME_TEXT[outcome as TryOutcome] ?? `The call ended with "${outcome}".`;
}

type JsonSchema = Record<string, unknown>;

function isRecord(v: unknown): v is JsonSchema {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

/** The property marker of a string that takes a file (`collhive.Attachment` / `attachment()`). */
export const ATTACHMENT_KEYWORD = "x-collhive-attachment";

function isFileProperty(prop: unknown): boolean {
  return isRecord(prop) && prop[ATTACHMENT_KEYWORD] === true;
}

function skeletonValue(schema: unknown): unknown {
  if (!isRecord(schema)) return "";
  if ("default" in schema) return schema.default;
  if (Array.isArray(schema.enum) && schema.enum.length > 0) return schema.enum[0];
  switch (schema.type) {
    case "integer":
    case "number": {
      const min = typeof schema.minimum === "number" ? schema.minimum : 0;
      return min;
    }
    case "boolean":
      return false;
    case "array":
      return [];
    case "object":
      return {};
    default:
      return "";
  }
}

/** A starting `arguments` object for *schema*: required properties first, then the rest
 * that have a default; defaults and the first enum value, strings as "". */
export function skeletonArguments(schema: unknown): Record<string, unknown> {
  if (!isRecord(schema) || !isRecord(schema.properties)) return {};
  const props = schema.properties;
  const required = Array.isArray(schema.required)
    ? schema.required.filter((r): r is string => typeof r === "string" && r in props)
    : [];
  const optionalWithDefault = Object.keys(props).filter(
    (k) => !required.includes(k) && isRecord(props[k]) && "default" in (props[k] as JsonSchema)
  );
  const out: Record<string, unknown> = {};
  // A file parameter is set by its file input, not typed.
  for (const k of [...required, ...optionalWithDefault]) {
    if (!isFileProperty(props[k])) out[k] = skeletonValue(props[k]);
  }
  return out;
}

export interface FileParameter {
  name: string;
  required: boolean;
  description: string;
}

/** The parameters of a tool that take a file, in the schema's order. */
export function fileParametersOf(schema: unknown): FileParameter[] {
  if (!isRecord(schema) || !isRecord(schema.properties)) return [];
  const required = Array.isArray(schema.required) ? (schema.required as unknown[]) : [];
  return Object.entries(schema.properties)
    .filter(([, prop]) => isFileProperty(prop))
    .map(([name, prop]) => ({
      name,
      required: required.includes(name),
      description: isRecord(prop) && typeof prop.description === "string" ? prop.description : "",
    }));
}

/** The token a Try it file stands behind in the arguments. */
export function attachmentToken(index: number): string {
  return `<attachment:${index}>`;
}

/** A file's bytes as base64 (what Try it sends). */
export function readFileAsBase64(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error ?? new Error("The file could not be read."));
    reader.onload = () => {
      const text = typeof reader.result === "string" ? reader.result : "";
      resolve(text.slice(text.indexOf(",") + 1));
    };
    reader.readAsDataURL(file);
  });
}

/** Base64 as a downloadable blob of *type*. */
export function base64ToBlob(data: string, type: string): Blob {
  const raw = atob(data);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return new Blob([bytes], { type });
}

export interface ParameterInfo {
  name: string;
  type: string;
  required: boolean;
  description: string;
}

/** The parameters of a tool's input schema, required ones first. */
export function parametersOf(schema: unknown): ParameterInfo[] {
  if (!isRecord(schema) || !isRecord(schema.properties)) return [];
  const required = Array.isArray(schema.required) ? (schema.required as unknown[]) : [];
  const rows = Object.entries(schema.properties).map(([name, p]) => {
    const prop = isRecord(p) ? p : {};
    const type =
      Array.isArray(prop.enum) && prop.enum.length > 0
        ? prop.enum.map((v) => JSON.stringify(v)).join(" | ")
        : typeof prop.type === "string"
          ? prop.type
          : "any";
    return {
      name,
      type,
      required: required.includes(name),
      description: typeof prop.description === "string" ? prop.description : "",
    };
  });
  return [...rows.filter((r) => r.required), ...rows.filter((r) => !r.required)];
}

/** The arguments textarea's text as an object, or why it is not one. */
export function parseArguments(
  text: string
): { ok: true; value: Record<string, unknown> } | { ok: false; error: string } {
  const t = text.trim();
  if (!t) return { ok: true, value: {} };
  let value: unknown;
  try {
    value = JSON.parse(t);
  } catch (e) {
    return {
      ok: false,
      error: `Not valid JSON: ${e instanceof Error ? e.message : "parse error"}`,
    };
  }
  if (!isRecord(value)) return { ok: false, error: "The arguments must be a JSON object." };
  if (new TextEncoder().encode(JSON.stringify(value)).length > SERVICE_TRY_ARGUMENTS_MAX_BYTES) {
    return {
      ok: false,
      error: `The arguments are at most ${SERVICE_TRY_ARGUMENTS_MAX_BYTES / 1024} KiB.`,
    };
  }
  return { ok: true, value };
}

export function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2) ?? "null";
  } catch {
    return String(value);
  }
}

// -- Secrets -------------------------------------------------------------------------

export function secretNameError(name: string): string | undefined {
  if (!name) return "Enter a name.";
  if (!SECRET_NAME_RE.test(name)) {
    return "Use capital letters, digits and underscores, starting with a letter (at most 64 characters).";
  }
  return undefined;
}

/** What a typed name becomes: upper-case, spaces and dashes to underscores. */
export function normalizeSecretName(text: string): string {
  return text.toUpperCase().replace(/[\s-]+/g, "_");
}

export function secretValueError(value: string): string | undefined {
  if (!value) return "Enter a value.";
  if (new TextEncoder().encode(value).length > SERVICE_SECRET_VALUE_MAX_BYTES) {
    return `A secret is at most ${SERVICE_SECRET_VALUE_MAX_BYTES / 1024} KiB.`;
  }
  return undefined;
}

// -- A stdio MCP service's tools -------------------------------------

/** How an admin classifies a tool: the server's own annotation, or an override. */
export type ToolClass = "server" | "read_only" | "write" | "destructive";

export const TOOL_CLASS_OPTIONS: readonly { value: ToolClass; label: string }[] = [
  { value: "server", label: "As the server says" },
  { value: "read_only", label: "Read-only" },
  { value: "write", label: "Write" },
  { value: "destructive", label: "Destructive" },
];

/** The class a tool's overrides add up to ("server" while it has none). */
export function toolClassOf(tool: ServiceToolResponse): ToolClass {
  if ((tool.read_only_override ?? null) === null && (tool.destructive_override ?? null) === null) {
    return "server";
  }
  if (tool.destructive) return "destructive";
  if (tool.read_only) return "read_only";
  return "write";
}

/** The overrides that make a tool *class* (null = the server's annotation). */
export function overridesOfClass(c: ToolClass): {
  read_only: boolean | null;
  destructive: boolean | null;
} {
  switch (c) {
    case "read_only":
      return { read_only: true, destructive: false };
    case "write":
      return { read_only: false, destructive: false };
    case "destructive":
      return { read_only: false, destructive: true };
    default:
      return { read_only: null, destructive: null };
  }
}

/** What the server itself calls a tool (before the admin's override). */
export function serverClassLabel(tool: ServiceToolResponse): string {
  if (tool.server_destructive) return "destructive";
  if (tool.server_read_only) return "read-only";
  return "a write";
}

/** "Read tools as me" rewrites a version's tools, so it is only for a version that is not the one
 * employees call: the newest version, when it is not the published one. */
export function canReadToolsAsMe(
  service: Pick<ServiceResponse, "latest_revision" | "published_revision">
): boolean {
  const latest = service.latest_revision;
  return latest !== null && latest !== undefined && latest.id !== service.published_revision?.id;
}

/**
 * The service tab that fixes a refusal, by the refusal's code (and field when
 * the code alone does not say), else null. Used by the Services list to link a
 * refused Enable to where the admin can act.
 */
export function serviceTabForRefusal(
  code: string | null,
  field: string | null
): { tab: string; label: string } | null {
  if (!code) return null;
  if (
    code.startsWith("oauth_") ||
    code === "auth_type_unsupported" ||
    code === "shared_credential_unsupported"
  )
    return { tab: "auth", label: "Open the Auth tab" };
  if (code.startsWith("launch_")) return { tab: "code", label: "Open the Code tab" };
  if (code.includes("secret")) return { tab: "secrets", label: "Open the Secrets tab" };
  if (code.includes("allowlist") || code.startsWith("public_web"))
    return { tab: "network", label: "Open the Network tab" };
  if (
    code.includes("package") ||
    code.startsWith("file_") ||
    code.startsWith("files_") ||
    code === "base_image_invalid"
  )
    return { tab: "packages", label: "Open the Packages tab" };
  if (code.startsWith("source_") || code === "runtime_invalid")
    return { tab: "code", label: "Open the Code tab" };
  if (field === "enabled" || field === null) return null;
  return { tab: "settings", label: "Open the Settings tab" };
}
