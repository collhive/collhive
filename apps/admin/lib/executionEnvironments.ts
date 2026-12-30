import type {
  ArgvGroup,
  EnvironmentGpu,
  EnvironmentToolResponse,
  EnvironmentToolSpec,
  ExecutionEnvironmentCreate,
  ExecutionEnvironmentRefusal,
  ExecutionEnvironmentResponse,
} from "@collhive/types";
import {
  type DaemonDraft,
  daemonBodyOf,
  daemonDraftOf,
  daemonFormPathOf,
  validateDaemons,
} from "@/lib/environmentDaemons";
import { type FileDraft, fileBodyOf, fileDraftOf, validateFiles } from "@/lib/environmentFiles";
import { checkSiteEntry, ENVIRONMENT_MAX_SITES } from "@/lib/networkAllowlist";
import { GPU_REFUSAL_CODES, gpuKindOf } from "@/lib/sandboxGpus";
import {
  type EnvironmentSizeBody,
  environmentSizeBodyOf,
  environmentSizeDraftOf,
  environmentSizeErrors,
} from "@/lib/sandboxSizes";

/**
 * Pure helpers behind the admin Environments pages: the
 * form's draft model, the parameter builder's JSON-schema generation, the
 * argv-token syntax, client validation and the placement of a server
 * refusal. The server is authoritative (`backend/environments/
 * validation.py`, run by `backend/services/execution_environments.py`, with
 * migration 0130's CHECKs behind it); the rules here mirror it so the admin
 * sees a problem as they type.
 */

// ── The ONE client copy of the server's bounds and patterns. ──────────────
// Source: `backend/constants.py` (`DEFAULT_ENVIRONMENT_*`,
// `ENVIRONMENT_*_MIN/_MAX`, `ENVIRONMENT_MAX_PACKAGES`,
// `ENVIRONMENT_MAX_TOOLS`, `ENVIRONMENT_ARGV_MAX_TOKENS`), the patterns in
// `backend/environments/validation.py` (`_PACKAGE_RE`, `_TOOL_NAME_RE`,
// `_PARAM_RE`, `_IMAGE_RE`) and the reserved names in
// `backend/db/constants.py::EnvironmentBuiltinTool`. Change them there
// first, then here.

/** Mirrors `DEFAULT_ENVIRONMENT_BASE_IMAGE`. */
export const DEFAULT_ENVIRONMENT_BASE_IMAGE = "debian:trixie-slim";
/** Mirrors `DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS` and its bounds. */
export const DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS = 900;
export const ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS = 60;
export const ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS = 86400;
/** Mirrors `DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS` and its bounds. */
export const DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS = 7200;
export const ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS = 300;
export const ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS = 86400;
/** Mirrors `DEFAULT_ENVIRONMENT_MAX_INSTANCES` and its bounds. */
export const DEFAULT_ENVIRONMENT_MAX_INSTANCES = 3;
export const ENVIRONMENT_MAX_INSTANCES_MIN = 1;
export const ENVIRONMENT_MAX_INSTANCES_MAX = 50;
/** Mirrors `DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT` and its bounds. */
export const DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT = 20;
export const ENVIRONMENT_HELPER_MAX_COUNT_MIN = 1;
export const ENVIRONMENT_HELPER_MAX_COUNT_MAX = 100;
/** Mirrors `DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES` and its bounds. */
export const DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES = 65536;
export const ENVIRONMENT_HELPER_MAX_BYTES_MIN = 1024;
export const ENVIRONMENT_HELPER_MAX_BYTES_MAX = 262144;
/** A live view's limits (pictures per second; the largest picture in bytes). */
export const DEFAULT_ENVIRONMENT_STREAM_MAX_FPS = 10;
export const ENVIRONMENT_STREAM_MAX_FPS_MIN = 1;
export const ENVIRONMENT_STREAM_MAX_FPS_MAX = 30;
export const DEFAULT_ENVIRONMENT_STREAM_MAX_FRAME_BYTES = 524288;
export const ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MIN = 16384;
export const ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MAX = 2097152;
/** Mirrors `ENVIRONMENT_MAX_PACKAGES`. */
export const ENVIRONMENT_MAX_PACKAGES = 200;
/** Mirrors `ENVIRONMENT_MAX_PIP_PACKAGES` / `ENVIRONMENT_MAX_NPM_PACKAGES`. */
export const ENVIRONMENT_MAX_PIP_PACKAGES = 200;
export const ENVIRONMENT_MAX_NPM_PACKAGES = 200;
/** Mirrors `ENVIRONMENT_MAX_TOOLS`. */
export const ENVIRONMENT_MAX_TOOLS = 50;
/** Mirrors `ENVIRONMENT_ARGV_MAX_TOKENS`. */
export const ENVIRONMENT_ARGV_MAX_TOKENS = 64;
/** Mirrors `DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS` and its bounds. */
export const DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS = 60;
export const ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS = 1;
export const ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS = 3600;

/** Mirrors `EnvironmentBuiltinTool`: every environment's built-in tools.
 * `exec` is reserved even while the exec tool is off. */
export const RESERVED_TOOL_NAMES: readonly string[] = [
  "session_start",
  "session_end",
  "exec",
  "read_file",
  "write_file",
  "import_attachment",
];

// Each pattern is anchored (the server uses `re.fullmatch`; a JS `$`
// without the `m` flag never matches before a trailing newline).
/** Mirrors `_PACKAGE_RE` (Debian Policy §5.6.1; never ending in `-`). */
export const PACKAGE_NAME_RE = /^[a-z0-9][a-z0-9+.-]*[a-z0-9+.]$/;
// The pip / npm list entries: the SAME patterns as
// `backend/environments/image.py` (`PIP_SPEC_PATTERN`, `NPM_SPEC_PATTERN`,
// `NPM_NAME_MAX_CHARS`) - a name with an optional version, nothing else.
// A pip name, or an npm name or range, ending in an archive / wheel extension is
// a local file install, not a registry package (`_ARCHIVE_EXTENSIONS`): refused
// by a lookahead, case-insensitively, per entry.
const ARCHIVE = `(?:${["whl", "zip", "tar", "tgz", "tar.gz", "tar.bz2", "tbz", "tar.xz", "txz"]
  .map((e) =>
    [...e]
      .map((c) => (/[a-z]/.test(c) ? `[${c}${c.toUpperCase()}]` : c === "." ? "\\." : c))
      .join("")
  )
  .join("|")})`;
const PIP_SPEC_PATTERN =
  `(?![^ ]*\\.${ARCHIVE}(?:[=!<>~, ]|$))` +
  "[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?(?:(?:==|!=|<=|>=|~=|<|>)[0-9A-Za-z][0-9A-Za-z.+!_*-]{0,63}(?:,(?:==|!=|<=|>=|~=|<|>)[0-9A-Za-z][0-9A-Za-z.+!_*-]{0,63}){0,7})?";
const NPM_SPEC_PATTERN =
  `(?![^ ]*\\.${ARCHIVE}(?:@| |$))` +
  "(?:@[a-z0-9](?:[a-z0-9._~-]{0,212}[a-z0-9])?/)?[a-z0-9](?:[a-z0-9._~-]{0,212}[a-z0-9])?(?:@[0-9A-Za-z^~<>=*][0-9A-Za-z.+^~<>=*-]{0,63})?";
export const PIP_SPEC_RE = new RegExp(`^${PIP_SPEC_PATTERN}$`);
export const NPM_SPEC_RE = new RegExp(`^${NPM_SPEC_PATTERN}$`);
export const NPM_NAME_MAX_CHARS = 214;

/** The apt packages each box adds to the build (`PYTHON_PREREQUISITES` /
 * `NODE_PREREQUISITES` in `backend/environments/image.py`). */
export const PYTHON_PREREQUISITES: readonly string[] = ["python3", "python3-venv"];
export const NODE_PREREQUISITES: readonly string[] = ["ca-certificates", "nodejs", "npm"];

/** The package name of a pip entry, normalised the way pip compares (PEP 503). */
export function pipSpecName(spec: string): string {
  const m = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?/.exec(spec);
  return (m ? m[0] : spec).replace(/[-_.]+/g, "-").toLowerCase();
}

/** The package name of an npm entry (the `@` of a scope is not a separator). */
export function npmSpecName(spec: string): string {
  const at = spec.indexOf("@", 1);
  return at === -1 ? spec : spec.slice(0, at);
}

/** Mirrors `_TOOL_NAME_RE`. */
export const TOOL_NAME_RE = /^[a-z][a-z0-9_]{0,63}$/;
/** Mirrors `_PARAM_RE` — a parameter (hence placeholder) name. */
export const PARAM_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const HOST_LABEL = "[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?";
const COMPONENT = "[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*";
/** Mirrors `_IMAGE_RE`: `[registry[:port]/]path[:tag][@sha256:digest]`. */
export const IMAGE_RE = new RegExp(
  `^(?:${HOST_LABEL}(?:\\.${HOST_LABEL})*(?::[0-9]+)?/)?` +
    `${COMPONENT}(?:/${COMPONENT})*` +
    "(?::[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?" +
    "(?:@sha256:[a-f0-9]{64})?$"
);

// ── The draft ────────────────────────────────────────────────────────────

export type ParamType = "string" | "integer" | "number" | "boolean";
export const PARAM_TYPES: readonly ParamType[] = ["string", "integer", "number", "boolean"];

/** A stored parameter as it was loaded: the property object exactly as
 * stored, and each editable field's text as first shown. A field whose
 * text still equals its loaded text writes the STORED value back unchanged
 * — never a value rebuilt from the text (which would trim, split or drop
 * what the REST API or the Admin Assistant may have stored). */
export interface StoredParam {
  prop: Record<string, unknown>;
  type: ParamType;
  description: string;
  enumText: string;
  pattern: string;
  minimum: string;
  maximum: string;
  allowLeadingDash: boolean;
}

/** One parameter as the builder edits it. `extra` keeps the keywords the
 * builder has no control for (`title`, `default`, `minLength`,
 * `maxLength`) for a parameter rebuilt after a type change. */
export interface ParamDraft {
  key: string;
  name: string;
  type: ParamType;
  description: string;
  required: boolean;
  /** Allowed values, one per line ("" = any value). */
  enumText: string;
  pattern: string;
  minimum: string;
  maximum: string;
  /** A string value may start with '-' (`x-collhive-allow-leading-dash`);
   * the runtime refuses one otherwise. Strings only. */
  allowLeadingDash: boolean;
  extra: Record<string, unknown>;
  /** The stored enum cannot be edited one per line without loss (a boolean
   * enum, a blank value, edge spaces, a line break): it is shown read-only
   * and kept exactly as stored. */
  enumLocked: boolean;
  /** As loaded; null for a parameter added in this session. */
  stored: StoredParam | null;
  /** The last valid name, so clearing and retyping a name still renames
   * its `{placeholder}`. */
  lastValidName: string;
}

export interface TokenDraft {
  key: string;
  value: string;
}

/** An "only when" group: its tokens are included only
 * when `when` holds — an optional parameter is given, or a boolean one is
 * true. Groups do not nest. */
export interface GroupDraft {
  key: string;
  when: string;
  tokens: TokenDraft[];
}

/** One item of a tool's command: a token or a group. */
export type ArgvItemDraft = TokenDraft | GroupDraft;

export function isGroupDraft(item: ArgvItemDraft): item is GroupDraft {
  return "tokens" in item;
}

export interface ToolDraft {
  key: string;
  name: string;
  description: string;
  params: ParamDraft[];
  argv: ArgvItemDraft[];
  timeout: string;
  readOnly: boolean;
  destructive: boolean;
  /** The tool shows the employee a live view while it runs. */
  liveView: boolean;
  /** The `input_schema` exactly as stored; null for a new tool. */
  storedSchema: Record<string, unknown> | null;
}

export interface PackageDraft {
  key: string;
  value: string;
}

export interface EnvironmentDraft {
  displayName: string;
  enabled: boolean;
  baseImage: string;
  packages: PackageDraft[];
  // The Python / Node.js boxes, their lists and the scripts switch.
  pythonEnabled: boolean;
  nodeEnabled: boolean;
  pipPackages: PackageDraft[];
  npmPackages: PackageDraft[];
  allowInstallScripts: boolean;
  // Files fetched when the image is built, each pinned by its SHA-256.
  files: FileDraft[];
  // Background processes started with every session's sandbox.
  daemons: DaemonDraft[];
  internetAccess: boolean;
  // With internet access on: limited to `sites` (true) or the whole public web (false).
  sitesOnly: boolean;
  sites: PackageDraft[];
  execToolEnabled: boolean;
  idleTimeout: string;
  maxLifetime: string;
  maxInstances: string;
  helperMaxCount: string;
  helperMaxBytes: string;
  // The live view's limits, for the tools that have one.
  streamMaxFps: string;
  streamMaxFrameBytes: string;
  // The sandbox size. Empty means "the runner's default"; memory and work
  // space are typed in GiB.
  cpus: string;
  memoryGib: string;
  workGib: string;
  // The GPU its sandboxes ask for (none, any, nvidia or amd).
  gpu: EnvironmentGpu;
  tools: ToolDraft[];
}

let keySeq = 0;
/** A stable React key for a new draft row (never an index). */
export function nextKey(prefix: string): string {
  keySeq += 1;
  return `${prefix}-${keySeq}`;
}

export function newParam(): ParamDraft {
  return {
    key: nextKey("param"),
    name: "",
    type: "string",
    description: "",
    required: true,
    enumText: "",
    pattern: "",
    minimum: "",
    maximum: "",
    allowLeadingDash: false,
    extra: {},
    enumLocked: false,
    stored: null,
    lastValidName: "",
  };
}

export function newToken(value = ""): TokenDraft {
  return { key: nextKey("token"), value };
}

/** A group holding `tokens` (at least one), on no parameter yet. */
export function newGroup(tokens: TokenDraft[] = [newToken()], when = ""): GroupDraft {
  return { key: nextKey("group"), when, tokens };
}

/** Turn the argument at `index` into an "only when" group holding it
 * (the program, at 0, never becomes one). */
export function groupArgvItem(items: ArgvItemDraft[], index: number): ArgvItemDraft[] {
  const item = items[index];
  if (index === 0 || !item || isGroupDraft(item)) return items;
  return items.map((x, i) => (i === index ? newGroup([item]) : x));
}

/** Turn the group at `index` back into plain arguments, in place. */
export function ungroupArgvItem(items: ArgvItemDraft[], index: number): ArgvItemDraft[] {
  const item = items[index];
  if (!item || !isGroupDraft(item)) return items;
  return [...items.slice(0, index), ...item.tokens, ...items.slice(index + 1)];
}

/** A stored argv item as a draft. */
export function argvItemDraftOf(item: string | ArgvGroup): ArgvItemDraft {
  if (typeof item === "string") return newToken(item);
  return newGroup(
    item.tokens.map((t) => newToken(t)),
    item.when
  );
}

/** The draft item as the body sends it. */
export function argvItemOf(item: ArgvItemDraft): string | ArgvGroup {
  return isGroupDraft(item)
    ? { when: item.when, tokens: item.tokens.map((t) => t.value) }
    : item.value;
}

/** Tokens the template holds, counting every group's tokens (what
 * `ENVIRONMENT_ARGV_MAX_TOKENS` bounds). */
export function argvTokenCount(items: ArgvItemDraft[]): number {
  return items.reduce((n, item) => n + (isGroupDraft(item) ? item.tokens.length : 1), 0);
}

/** The command line as the admin reads it: tokens joined by spaces, each
 * group as `[only when <param> is given|true: <tokens>]`. */
export function argvPreview(items: ArgvItemDraft[], params: ParamDraft[]): string {
  return items
    .map((item) => {
      if (!isGroupDraft(item)) return item.value;
      const p = params.find((q) => q.name === item.when);
      const when = item.when
        ? `${item.when} ${p?.type === "boolean" ? "is true" : "is given"}`
        : "…";
      return `[only when ${when}: ${item.tokens.map((t) => t.value).join(" ")}]`;
    })
    .join(" ");
}

export function newTool(): ToolDraft {
  return {
    key: nextKey("tool"),
    name: "",
    description: "",
    params: [],
    argv: [newToken()],
    timeout: String(DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS),
    readOnly: false,
    destructive: false,
    liveView: false,
    storedSchema: null,
  };
}

export function newPackage(value = ""): PackageDraft {
  return { key: nextKey("package"), value };
}

export const EMPTY_ENVIRONMENT_DRAFT: () => EnvironmentDraft = () => ({
  displayName: "",
  enabled: true,
  baseImage: DEFAULT_ENVIRONMENT_BASE_IMAGE,
  packages: [],
  pythonEnabled: false,
  nodeEnabled: false,
  pipPackages: [],
  npmPackages: [],
  allowInstallScripts: false,
  files: [],
  daemons: [],
  internetAccess: false,
  sitesOnly: false,
  sites: [],
  execToolEnabled: false,
  idleTimeout: String(DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS),
  maxLifetime: String(DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS),
  maxInstances: String(DEFAULT_ENVIRONMENT_MAX_INSTANCES),
  helperMaxCount: String(DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT),
  helperMaxBytes: String(DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES),
  streamMaxFps: String(DEFAULT_ENVIRONMENT_STREAM_MAX_FPS),
  streamMaxFrameBytes: String(DEFAULT_ENVIRONMENT_STREAM_MAX_FRAME_BYTES),
  cpus: "",
  memoryGib: "",
  workGib: "",
  gpu: "none",
  tools: [],
});

function isParamType(value: unknown): value is ParamType {
  return typeof value === "string" && (PARAM_TYPES as readonly string[]).includes(value);
}

/** Mirrors `ALLOW_LEADING_DASH_KEYWORD` in `backend/environments/validation.py`. */
export const ALLOW_LEADING_DASH_KEYWORD = "x-collhive-allow-leading-dash";

/** The property marker of a string input that takes a secret the employee types for the model to
 * hand to the tool (the assistant never sees it). Set by the definition, shown, never edited here. */
export const SECRET_KEYWORD = "x-collhive-secret";

/** The names of the inputs of an `input_schema` that take a secret, in schema order. */
export function secretInputNames(schema: unknown): string[] {
  const props = (schema as { properties?: unknown } | null)?.properties;
  if (!props || typeof props !== "object" || Array.isArray(props)) return [];
  return Object.entries(props as Record<string, unknown>)
    .filter(([, p]) => (p as Record<string, unknown> | null)?.[SECRET_KEYWORD] === true)
    .map(([name]) => name);
}

/** What Studio says where a workspace that takes secrets has no model-written code. */
export const WORKSPACE_TAKES_SECRETS_NOTICE =
  "The command tool, file writing and helpers are off because this workspace takes secrets.";

/** Whether a draft's tools take a secret: the workspace then offers no model-written code
 * (the backend decides the same: `takes_secrets`). */
export function draftTakesSecrets(draft: Pick<EnvironmentDraft, "tools">): boolean {
  return draft.tools.some((t) => secretInputNames(t.storedSchema).length > 0);
}

const PARAM_OWN_KEYS = new Set([
  "type",
  "description",
  "enum",
  "pattern",
  "minimum",
  "maximum",
  ALLOW_LEADING_DASH_KEYWORD,
]);

/** The stored enum as one value per line, or null when that would lose
 * something (see `ParamDraft.enumLocked`). */
function enumTextOf(values: unknown[], type: ParamType): string | null {
  if (type === "boolean") return null;
  const lines: string[] = [];
  for (const v of values) {
    if (type === "string" ? typeof v !== "string" : typeof v !== "number") return null;
    const line = String(v);
    if (line === "" || line !== line.trim() || /[\r\n]/.test(line)) return null;
    lines.push(line);
  }
  return lines.join("\n");
}

function paramDraftOf(name: string, prop: unknown, required: boolean): ParamDraft {
  const p = (prop && typeof prop === "object" ? prop : {}) as Record<string, unknown>;
  const extra: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(p)) if (!PARAM_OWN_KEYS.has(k)) extra[k] = v;
  const num = (v: unknown) => (typeof v === "number" ? String(v) : "");
  const type: ParamType = isParamType(p.type) ? p.type : "string";
  const enumText = Array.isArray(p.enum) ? enumTextOf(p.enum, type) : "";
  const fields = {
    type,
    description: typeof p.description === "string" ? p.description : "",
    enumText: enumText ?? "",
    pattern: typeof p.pattern === "string" ? p.pattern : "",
    minimum: num(p.minimum),
    maximum: num(p.maximum),
    allowLeadingDash: p[ALLOW_LEADING_DASH_KEYWORD] === true,
  };
  return {
    key: nextKey("param"),
    name,
    required,
    ...fields,
    extra,
    enumLocked: enumText === null,
    stored: { prop: { ...p }, ...fields },
    lastValidName: PARAM_NAME_RE.test(name) ? name : "",
  };
}

/** A stored tool as the editor's draft (the schema read back into rows). */
export function toolDraftOf(tool: EnvironmentToolSpec | EnvironmentToolResponse): ToolDraft {
  const schema = (tool.input_schema ?? {}) as Record<string, unknown>;
  const properties = (
    schema.properties && typeof schema.properties === "object" ? schema.properties : {}
  ) as Record<string, unknown>;
  const required = Array.isArray(schema.required) ? (schema.required as unknown[]) : [];
  return {
    key: nextKey("tool"),
    name: tool.name,
    description: tool.description ?? "",
    params: Object.entries(properties).map(([name, prop]) =>
      paramDraftOf(name, prop, required.includes(name))
    ),
    argv: tool.argv_template.map(argvItemDraftOf),
    timeout: String(tool.timeout_seconds ?? DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS),
    readOnly: Boolean(tool.read_only),
    destructive: Boolean(tool.destructive),
    liveView: Boolean(tool.live_view),
    storedSchema: { ...schema },
  };
}

/** A stored environment as the form's draft. */
export function environmentDraftOf(env: ExecutionEnvironmentResponse): EnvironmentDraft {
  return {
    displayName: env.display_name,
    enabled: env.enabled,
    baseImage: env.base_image,
    packages: env.packages.map((p) => newPackage(p)),
    pythonEnabled: env.python_enabled,
    nodeEnabled: env.node_enabled,
    pipPackages: env.pip_packages.map((p) => newPackage(p)),
    npmPackages: env.npm_packages.map((p) => newPackage(p)),
    allowInstallScripts: env.allow_install_scripts,
    files: (env.files ?? []).map(fileDraftOf),
    daemons: (env.daemons ?? []).map(daemonDraftOf),
    internetAccess: env.internet_access,
    sitesOnly: env.network_allowlist != null,
    sites: (env.network_allowlist ?? []).map((s) => newPackage(s)),
    execToolEnabled: env.exec_tool_enabled,
    idleTimeout: String(env.idle_timeout_seconds),
    maxLifetime: String(env.max_lifetime_seconds),
    maxInstances: String(env.max_instances),
    helperMaxCount: String(env.helper_max_count),
    helperMaxBytes: String(env.helper_max_bytes),
    streamMaxFps: String(env.stream_max_fps ?? DEFAULT_ENVIRONMENT_STREAM_MAX_FPS),
    streamMaxFrameBytes: String(
      env.stream_max_frame_bytes ?? DEFAULT_ENVIRONMENT_STREAM_MAX_FRAME_BYTES
    ),
    ...environmentSizeDraftOf(env),
    gpu: gpuKindOf(env.gpu),
    tools: env.tools.map(toolDraftOf),
  };
}

// ── The parameter builder's JSON schema ──────────────────────────────────

/** The allowed-values lines, trimmed, blanks dropped. */
export function enumLines(text: string): string[] {
  return text
    .split("\n")
    .map((v) => v.trim())
    .filter((v) => v !== "");
}

/** A JSON number literal (what the server receives: `1e3` is just 1000
 * in JSON, which `validation.py`'s `_is_number` accepts); `0x10`,
 * `Infinity`, `.5` and the like are refused rather than coerced. */
const JSON_NUMBER_RE = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/;

function parseNumber(text: string): number | null {
  const trimmed = text.trim();
  if (!JSON_NUMBER_RE.test(trimmed)) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

function typeFits(value: unknown, type: ParamType): boolean {
  if (type === "string") return typeof value === "string";
  if (type === "boolean") return typeof value === "boolean";
  if (typeof value !== "number") return false;
  return type === "number" || Number.isInteger(value);
}

function enumOf(p: ParamDraft): unknown[] | null {
  if (p.type === "boolean") return null;
  const values = enumLines(p.enumText);
  if (!values.length) return null;
  return p.type === "string" ? values : values.map((v) => Number(v));
}

/** A stored parameter of unchanged type: the stored object, with only the
 * fields the admin edited replaced (in place, so the key order holds). */
function editedPropertyOf(p: ParamDraft, s: StoredParam): Record<string, unknown> {
  const out: Record<string, unknown> = { ...s.prop };
  const put = (key: string, value: unknown) => {
    if (value === undefined) delete out[key];
    else out[key] = value;
  };
  if (p.description !== s.description) put("description", p.description.trim() || undefined);
  if (!p.enumLocked && p.enumText !== s.enumText) put("enum", enumOf(p) ?? undefined);
  if (p.type === "string" && p.pattern !== s.pattern) put("pattern", p.pattern || undefined);
  if (p.type === "string" && p.allowLeadingDash !== s.allowLeadingDash) {
    put(ALLOW_LEADING_DASH_KEYWORD, p.allowLeadingDash || undefined);
  }
  if (p.type === "integer" || p.type === "number") {
    if (p.minimum !== s.minimum) put("minimum", parseNumber(p.minimum) ?? undefined);
    if (p.maximum !== s.maximum) put("maximum", parseNumber(p.maximum) ?? undefined);
  }
  return out;
}

/** One property of the generated schema. A stored parameter whose type is
 * unchanged keeps every value the admin did not edit, byte for byte. A new
 * parameter, or one whose type changed, is built afresh with only the
 * keywords that apply to its type (the server refuses the others). */
export function propertySchemaOf(p: ParamDraft): Record<string, unknown> {
  if (p.stored && p.stored.type === p.type) return editedPropertyOf(p, p.stored);
  const out: Record<string, unknown> = {};
  if (typeof p.extra.title === "string") out.title = p.extra.title;
  if ("default" in p.extra && typeFits(p.extra.default, p.type)) out.default = p.extra.default;
  if (p.type === "string") {
    for (const k of ["minLength", "maxLength"]) if (k in p.extra) out[k] = p.extra[k];
  }
  out.type = p.type;
  if (p.description.trim()) out.description = p.description.trim();
  const values = enumOf(p);
  if (values) out.enum = values;
  if (p.type === "string" && p.pattern !== "") out.pattern = p.pattern;
  if (p.type === "string" && p.allowLeadingDash) out[ALLOW_LEADING_DASH_KEYWORD] = true;
  if (p.type === "integer" || p.type === "number") {
    const min = parseNumber(p.minimum);
    const max = parseNumber(p.maximum);
    if (min !== null) out.minimum = min;
    if (max !== null) out.maximum = max;
  }
  return out;
}

/** Same members, ignoring order and repeats — a stored `required` of
 * `["a", "a"]` (which the server accepts) matches `["a"]` and is kept. */
function sameSet(a: unknown[], b: string[]): boolean {
  const left = new Set(a);
  const right = new Set<unknown>(b);
  return left.size === right.size && [...right].every((n) => left.has(n));
}

/** The tool's `input_schema`, generated from its parameter rows — the
 * admin never edits the JSON. A stored tool starts from its stored schema
 * (other keywords, key order, a `required` list in its stored order) and
 * replaces only what the rows changed, so a load → save with no edit sends
 * it back identical. */
export function buildInputSchema(tool: ToolDraft): Record<string, unknown> {
  const properties: Record<string, unknown> = {};
  for (const p of tool.params) properties[p.name] = propertySchemaOf(p);
  const required = tool.params.filter((p) => p.required).map((p) => p.name);
  const stored = tool.storedSchema;
  if (!stored) {
    return {
      additionalProperties: false,
      type: "object",
      properties,
      ...(required.length ? { required } : {}),
    };
  }
  const out: Record<string, unknown> = { ...stored, type: "object" };
  if ("properties" in stored || tool.params.length) out.properties = properties;
  const storedRequired = Array.isArray(stored.required) ? (stored.required as unknown[]) : null;
  if (!(storedRequired && sameSet(storedRequired, required))) {
    if (required.length) out.required = required;
    else delete out.required;
  }
  return out;
}

// ── argv tokens ──────────────────────────────────────────────────────────

export type ArgvPart = { literal: string } | { placeholder: string };

/** Mirrors `backend/environments/validation.py::parse_argv_token`: `{{` /
 * `}}` are literal braces, `{name}` a placeholder; any other brace throws. */
export function parseArgvToken(token: string): ArgvPart[] {
  const parts: ArgvPart[] = [];
  let literal = "";
  let i = 0;
  while (i < token.length) {
    const char = token[i];
    if (char === "{" && token.startsWith("{{", i)) {
      literal += "{";
      i += 2;
    } else if (char === "}" && token.startsWith("}}", i)) {
      literal += "}";
      i += 2;
    } else if (char === "{") {
      const end = token.indexOf("}", i + 1);
      const name = end !== -1 ? token.slice(i + 1, end) : "";
      if (end === -1 || !PARAM_NAME_RE.test(name)) {
        throw new Error(
          "A '{' here does not open a {parameter} placeholder (write '{{' for a literal brace)."
        );
      }
      if (literal) {
        parts.push({ literal });
        literal = "";
      }
      parts.push({ placeholder: name });
      i = end + 1;
    } else if (char === "}") {
      throw new Error("An unmatched '}' (write '}}' for a literal brace).");
    } else {
      literal += char;
      i += 1;
    }
  }
  if (literal) parts.push({ literal });
  return parts;
}

function serializeArgvParts(parts: ArgvPart[]): string {
  return parts
    .map((p) =>
      "placeholder" in p
        ? `{${p.placeholder}}`
        : p.literal.replace(/\{/g, "{{").replace(/\}/g, "}}")
    )
    .join("");
}

/** The placeholder names in a token ([] when it does not parse). */
export function placeholdersIn(token: string): string[] {
  try {
    return parseArgvToken(token)
      .filter((p): p is { placeholder: string } => "placeholder" in p)
      .map((p) => p.placeholder);
  } catch {
    return [];
  }
}

/** `{from}` → `{to}` in every token where it is a real placeholder; a
 * token that does not parse is left as typed. */
export function renamePlaceholder(tokens: TokenDraft[], from: string, to: string): TokenDraft[] {
  if (!from || from === to) return tokens;
  return tokens.map((t) => {
    let parts: ArgvPart[];
    try {
      parts = parseArgvToken(t.value);
    } catch {
      return t;
    }
    if (!parts.some((p) => "placeholder" in p && p.placeholder === from)) return t;
    const renamed = parts.map((p) =>
      "placeholder" in p && p.placeholder === from ? { placeholder: to } : p
    );
    return { ...t, value: serializeArgvParts(renamed) };
  });
}

/** A parameter renamed `from` → `to` across a tool's command: its
 * `{placeholder}` in every token (groups' included) and every group's
 * condition on it. */
export function renameParamInArgv(
  items: ArgvItemDraft[],
  from: string,
  to: string
): ArgvItemDraft[] {
  if (!from || from === to) return items;
  const plain = items.filter((i): i is TokenDraft => !isGroupDraft(i));
  const renamed = new Map(renamePlaceholder(plain, from, to).map((t) => [t.key, t]));
  return items.map((item) => {
    if (!isGroupDraft(item)) return renamed.get(item.key) ?? item;
    const tokens = renamePlaceholder(item.tokens, from, to);
    const when = item.when === from ? to : item.when;
    const same = when === item.when && tokens.every((t, m) => t === item.tokens[m]);
    return same ? item : { ...item, when, tokens };
  });
}

/** Insert `{name}` into `value` at `position` (clamped). */
export function insertPlaceholder(value: string, position: number, name: string): string {
  const at = safeInsertPosition(value, Math.max(0, Math.min(position, value.length)));
  return `${value.slice(0, at)}{${name}}${value.slice(at)}`;
}

/** `next` (a just-saved definition, read back) with the keys of `prev`
 * (the draft that was saved): packages, tools and argv tokens by index (the
 * server keeps those lists' order), parameters by name (it does not). Keeps React state keyed on a
 * row (a tool's expanded state) across a save. */
export function carryDraftKeys(next: EnvironmentDraft, prev: EnvironmentDraft): EnvironmentDraft {
  const keep = <T extends { key: string }>(rows: T[], old: { key: string }[]) =>
    rows.map((r, i) => (old[i] ? { ...r, key: old[i].key } : r));
  return {
    ...next,
    packages: keep(next.packages, prev.packages),
    pipPackages: keep(next.pipPackages, prev.pipPackages),
    npmPackages: keep(next.npmPackages, prev.npmPackages),
    files: keep(next.files, prev.files),
    daemons: keep(next.daemons, prev.daemons),
    sites: keep(next.sites, prev.sites),
    tools: keep(next.tools, prev.tools).map((t, i) => {
      const before = prev.tools[i];
      if (!before) return t;
      // Parameters by NAME: `input_schema` is JSONB, so the saved
      // properties come back with their keys re-sorted.
      const params = t.params.map((p) => {
        const old = before.params.find((q) => q.name === p.name);
        return old ? { ...p, key: old.key } : p;
      });
      const argv = keep(t.argv, before.argv).map((item, k) => {
        const old = before.argv[k];
        return isGroupDraft(item) && old && isGroupDraft(old)
          ? { ...item, tokens: keep(item.tokens, old.tokens) }
          : item;
      });
      return { ...t, params, argv };
    }),
  };
}

/** Where to put `{name}` when the caret is at `position`: never inside a
 * `{{` / `}}` escape or an existing `{placeholder}` — it moves past it. */
export function safeInsertPosition(value: string, position: number): number {
  let i = 0;
  while (i < value.length) {
    if (value.startsWith("{{", i) || value.startsWith("}}", i)) {
      if (position === i + 1) return i + 2;
      i += 2;
    } else if (value[i] === "{") {
      const end = value.indexOf("}", i + 1);
      if (end === -1) return position;
      if (position > i && position <= end) return end + 1;
      i = end + 1;
    } else {
      i += 1;
    }
  }
  return position;
}

/** The DOM id of a list-level error message (one with no input of its
 * own), so the control nearest to it can point `aria-describedby` at it. */
export function listErrorId(path: string): string {
  return `env-error-${path.replace(/[^A-Za-z0-9]+/g, "-")}`;
}

// ── Errors, by path ──────────────────────────────────────────────────────

/** Inline errors keyed by the server's own field paths (`packages[2]`,
 * `tools[0].argv_template[1]`), plus the builder's rows, which the server
 * names by parameter: `tools[i].params[j]` (and `.name` / `.enum` /
 * `.minimum` / `.maximum` for the client's own checks). */
export type EnvironmentErrors = Record<string, string>;

export const toolPath = (i: number) => `tools[${i}]`;
export const paramPath = (i: number, j: number) => `tools[${i}].params[${j}]`;

/** Whether any error sits inside tool *i* (its section cannot collapse). */
export function toolHasError(errors: EnvironmentErrors, i: number): boolean {
  const prefix = `${toolPath(i)}.`;
  return Object.keys(errors).some((k) => k.startsWith(prefix));
}

function wholeNumber(text: string): number | null {
  const trimmed = text.trim();
  return /^\d+$/.test(trimmed) ? Number(trimmed) : null;
}

function rangeError(text: string, min: number, max: number): string | null {
  const n = wholeNumber(text);
  if (n === null || n < min || n > max) return `Enter a whole number from ${min} to ${max}.`;
  return null;
}

function validateParams(tool: ToolDraft, i: number, errors: EnvironmentErrors): void {
  const seen = new Set<string>();
  tool.params.forEach((p, j) => {
    const at = paramPath(i, j);
    if (!PARAM_NAME_RE.test(p.name)) {
      errors[`${at}.name`] = p.name
        ? "Letters, digits and '_', starting with a letter or '_' (at most 64)."
        : "Name the parameter.";
    } else if (seen.has(p.name)) {
      errors[`${at}.name`] = `Two parameters are named '${p.name}'.`;
    }
    seen.add(p.name);
    if (p.type === "integer" || p.type === "number") {
      const bad = enumLines(p.enumText).find((v) => {
        const n = parseNumber(v);
        return n === null || (p.type === "integer" && !Number.isInteger(n));
      });
      if (bad !== undefined) {
        errors[`${at}.enum`] =
          p.type === "integer" ? `'${bad}' is not a whole number.` : `'${bad}' is not a number.`;
      }
      for (const k of ["minimum", "maximum"] as const) {
        if (p[k].trim() !== "" && parseNumber(p[k]) === null) {
          errors[`${at}.${k}`] = "Enter a number, or leave it empty.";
        }
      }
    }
    if (p.type === "string" && !errors[at] && dashedValueOf(propertySchemaOf(p))) {
      errors[at] = LEADING_DASH_VALUE_TEXT;
    }
  });
}

/** Mirrors `input_schema_value_leading_dash`: the shown text. */
export const LEADING_DASH_VALUE_TEXT =
  "Values starting with '-' need 'Allow values starting with -': a default or allowed value here starts with '-'.";

/** The first default or allowed value of a string property (as it will be
 * sent) that starts with '-' while the property does not allow it. */
function dashedValueOf(prop: Record<string, unknown>): string | null {
  if (prop[ALLOW_LEADING_DASH_KEYWORD] === true) return null;
  const values = [
    ...(Array.isArray(prop.enum) ? prop.enum : []),
    ...("default" in prop ? [prop.default] : []),
  ];
  const dashed = values.find((v) => typeof v === "string" && v.startsWith("-"));
  return typeof dashed === "string" ? dashed : null;
}

/** The placeholder names in one token, or the token's own error. */
function tokenPlaceholders(value: string): { names: string[] } | { error: string } {
  if (value.includes("\0")) return { error: "An argument cannot contain a NUL byte." };
  try {
    return {
      names: parseArgvToken(value)
        .filter((p): p is { placeholder: string } => "placeholder" in p)
        .map((p) => p.placeholder),
    };
  } catch (e) {
    return { error: (e as Error).message };
  }
}

function validateArgv(tool: ToolDraft, i: number, errors: EnvironmentErrors): void {
  const at = `${toolPath(i)}.argv_template`;
  if (tool.argv.length === 0) {
    errors[at] = "Add the program to run.";
    return;
  }
  const count = argvTokenCount(tool.argv);
  if (count > ENVIRONMENT_ARGV_MAX_TOKENS) {
    errors[at] =
      `At most ${ENVIRONMENT_ARGV_MAX_TOKENS} arguments, counting those inside ` +
      `"only when" groups (this command has ${count}).`;
  }
  const params = new Map(tool.params.filter((p) => p.name).map((p) => [p.name, p]));
  const used = new Set<string>();
  const checkToken = (value: string, tokenAt: string) => {
    const parsed = tokenPlaceholders(value);
    if ("error" in parsed) {
      errors[tokenAt] = parsed.error;
      return;
    }
    for (const name of parsed.names) {
      const p = params.get(name);
      if (!p) {
        errors[tokenAt] = `{${name}} names no parameter of this tool.`;
        return;
      }
      used.add(name);
      if (p.type === "boolean") {
        errors[tokenAt] =
          `{${name}} is a true/false parameter: use it as an "only when" condition, ` +
          "never as a value in an argument.";
        return;
      }
    }
  };
  tool.argv.forEach((item, k) => {
    const itemAt = `${at}[${k}]`;
    if (k === 0) {
      if (isGroupDraft(item)) {
        // A group cannot be the program (refused below), but what it names
        // is still "used": the server stops at this item, so reporting
        // "{x} is not used" too would be an error the server never makes.
        if (params.has(item.when)) used.add(item.when);
        for (const t of item.tokens) {
          const parsed = tokenPlaceholders(t.value);
          if ("names" in parsed) for (const n of parsed.names) if (params.has(n)) used.add(n);
        }
      }
      const parsed = isGroupDraft(item) ? null : tokenPlaceholders(item.value);
      if (parsed && "error" in parsed) {
        errors[itemAt] = parsed.error;
      } else if (
        !parsed ||
        isGroupDraft(item) ||
        parsed.names.length ||
        !item.value ||
        item.value.startsWith("-")
      ) {
        errors[itemAt] =
          "The program to run: a fixed name that does not start with '-', never a {parameter} or an \"only when\" group.";
      }
      return;
    }
    if (!isGroupDraft(item)) {
      checkToken(item.value, itemAt);
      return;
    }
    const p = params.get(item.when);
    if (!p) {
      errors[`${itemAt}.when`] = item.when
        ? `'${item.when}' names no parameter of this tool.`
        : "Pick the parameter this group depends on.";
    } else if (p.required && p.type !== "boolean") {
      used.add(p.name);
      errors[`${itemAt}.when`] =
        `'${p.name}' is required, so this group would always be included: make it optional, or turn the group back into plain arguments.`;
    } else {
      used.add(p.name);
    }
    if (item.tokens.length === 0) {
      errors[itemAt] = 'An "only when" group needs at least one argument.';
      return;
    }
    item.tokens.forEach((t, m) => {
      checkToken(t.value, `${itemAt}.tokens[${m}]`);
    });
  });
  const unused = tool.params.map((p) => p.name).filter((n) => n && !used.has(n));
  if (unused.length && !errors[at]) {
    errors[at] =
      `Use every parameter in an argument or as an "only when" condition: ${unused.map((n) => `{${n}}`).join(", ")} ` +
      `${unused.length === 1 ? "is" : "are"} not used.`;
  }
}

function checkSpecList(
  errors: EnvironmentErrors,
  field: "pip_packages" | "npm_packages",
  rows: PackageDraft[],
  rules: {
    enabled: boolean;
    box: string;
    limit: number;
    kind: string;
    re: RegExp;
    name: (spec: string) => string;
    hint: string;
  }
) {
  if (rows.length > 0 && !rules.enabled) {
    errors[field] =
      `Check ${rules.box} to use ${rules.kind === "npm" ? "an" : "a"} ${rules.kind} package list.`;
    return;
  }
  if (rows.length > rules.limit) errors[field] = `At most ${rules.limit} ${rules.kind} packages.`;
  const seen = new Set<string>();
  rows.forEach((p, j) => {
    const tooLong = rules.kind === "npm" && npmSpecName(p.value).length > NPM_NAME_MAX_CHARS;
    if (!rules.re.test(p.value) || tooLong) {
      errors[`${field}[${j}]`] = p.value
        ? `'${p.value}' is not ${rules.kind === "npm" ? "an" : "a"} ${rules.kind} package. ${rules.hint}`
        : "Enter a package, or remove this row.";
      return;
    }
    const name = rules.name(p.value);
    if (seen.has(name)) errors[`${field}[${j}]`] = `'${name}' is listed twice.`;
    seen.add(name);
  });
}

/** Every problem with a draft, by path — `{}` when it may be saved. The
 * same rules as the server, all reported at once (the server stops at the
 * first). */
export function validateEnvironmentDraft(
  draft: EnvironmentDraft,
  stored?: EnvironmentDraft
): EnvironmentErrors {
  const errors: EnvironmentErrors = {};
  if (!draft.displayName.trim()) errors.display_name = "Enter a display name.";
  if (!IMAGE_RE.test(draft.baseImage)) {
    errors.base_image = "Enter a container image reference, like 'debian:trixie-slim'.";
  }
  if (draft.packages.length > ENVIRONMENT_MAX_PACKAGES) {
    errors.packages = `At most ${ENVIRONMENT_MAX_PACKAGES} packages.`;
  }
  const seenPackages = new Set<string>();
  draft.packages.forEach((p, j) => {
    if (!PACKAGE_NAME_RE.test(p.value)) {
      errors[`packages[${j}]`] = p.value
        ? "Not a Debian package name: lower-case letters, digits, '+', '-' and '.', at least two characters, never ending in '-'."
        : "Enter a package name, or remove this row.";
    } else if (seenPackages.has(p.value)) {
      errors[`packages[${j}]`] = `'${p.value}' is listed twice.`;
    }
    seenPackages.add(p.value);
  });
  checkSpecList(errors, "pip_packages", draft.pipPackages, {
    enabled: draft.pythonEnabled,
    box: "Python",
    limit: ENVIRONMENT_MAX_PIP_PACKAGES,
    kind: "pip",
    re: PIP_SPEC_RE,
    name: pipSpecName,
    hint: "Write a name, optionally with a version: pandas, pandas==2.2.3, pandas>=2,<3. No extras, markers, URLs, paths or spaces.",
  });
  checkSpecList(errors, "npm_packages", draft.npmPackages, {
    enabled: draft.nodeEnabled,
    box: "Node.js",
    limit: ENVIRONMENT_MAX_NPM_PACKAGES,
    kind: "npm",
    re: NPM_SPEC_RE,
    name: npmSpecName,
    hint: "Write a lower-case name, optionally scoped, optionally with a version or range: lodash, lodash@4.17.21, @types/node@^20. No URLs, git, file or path specs, no spaces.",
  });
  Object.assign(errors, validateFiles(draft.files));
  Object.assign(errors, validateDaemons(draft.daemons));
  const idle = rangeError(
    draft.idleTimeout,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS
  );
  const life = rangeError(
    draft.maxLifetime,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS
  );
  if (idle) errors.idle_timeout_seconds = idle;
  if (life) errors.max_lifetime_seconds = life;
  if (!idle && !life && Number(draft.idleTimeout) > Number(draft.maxLifetime)) {
    errors.idle_timeout_seconds = "The idle timeout cannot exceed the maximum lifetime.";
  }
  const instances = rangeError(
    draft.maxInstances,
    ENVIRONMENT_MAX_INSTANCES_MIN,
    ENVIRONMENT_MAX_INSTANCES_MAX
  );
  if (instances) errors.max_instances = instances;
  const helperCount = rangeError(
    draft.helperMaxCount,
    ENVIRONMENT_HELPER_MAX_COUNT_MIN,
    ENVIRONMENT_HELPER_MAX_COUNT_MAX
  );
  if (helperCount) errors.helper_max_count = helperCount;
  const helperBytes = rangeError(
    draft.helperMaxBytes,
    ENVIRONMENT_HELPER_MAX_BYTES_MIN,
    ENVIRONMENT_HELPER_MAX_BYTES_MAX
  );
  if (helperBytes) errors.helper_max_bytes = helperBytes;
  const streamFps = rangeError(
    draft.streamMaxFps,
    ENVIRONMENT_STREAM_MAX_FPS_MIN,
    ENVIRONMENT_STREAM_MAX_FPS_MAX
  );
  if (streamFps) errors.stream_max_fps = streamFps;
  const streamBytes = rangeError(
    draft.streamMaxFrameBytes,
    ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MIN,
    ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MAX
  );
  if (streamBytes) errors.stream_max_frame_bytes = streamBytes;
  Object.assign(errors, environmentSizeErrors(draft, stored));
  if (draft.internetAccess && draft.sitesOnly) {
    if (draft.sites.length === 0) {
      errors.network_allowlist = "Add at least one site, or allow the whole public web.";
    } else if (draft.sites.length > ENVIRONMENT_MAX_SITES) {
      errors.network_allowlist = `At most ${ENVIRONMENT_MAX_SITES} sites.`;
    }
    draft.sites.forEach((s, j) => {
      const checked = checkSiteEntry(s.value);
      if (checked.error) errors[`network_allowlist[${j}]`] = checked.error;
    });
  }

  if (draft.tools.length > ENVIRONMENT_MAX_TOOLS) {
    errors.tools = `At most ${ENVIRONMENT_MAX_TOOLS} tools.`;
  }
  const seenTools = new Set<string>();
  draft.tools.forEach((tool, i) => {
    const at = toolPath(i);
    if (RESERVED_TOOL_NAMES.includes(tool.name)) {
      errors[`${at}.name`] =
        `'${tool.name}' is a built-in tool of every environment (${RESERVED_TOOL_NAMES.join(", ")}); choose another name.`;
    } else if (!TOOL_NAME_RE.test(tool.name)) {
      errors[`${at}.name`] = tool.name
        ? "Lower-case letters, digits and '_', starting with a letter (at most 64)."
        : "Name the tool.";
    } else if (seenTools.has(tool.name)) {
      errors[`${at}.name`] = `Two tools are named '${tool.name}'.`;
    }
    seenTools.add(tool.name);
    validateParams(tool, i, errors);
    validateArgv(tool, i, errors);
    const timeout = rangeError(
      tool.timeout,
      ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
      ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS
    );
    if (timeout) errors[`${at}.timeout_seconds`] = timeout;
    if (tool.readOnly && tool.destructive) {
      errors[`${at}.read_only`] = "A tool cannot be both read-only and destructive.";
    }
  });
  return errors;
}

// ── Request bodies ───────────────────────────────────────────────────────

/** The full definition the form saves. It never carries `runner_id`: this form does
 * not choose a runner, and on a PATCH an omitted `runner_id` means unchanged while an explicit
 * null would move the environment to the default runner. The same goes for the sandbox size
 * (`cpus`, `memory_mib`, `work_mib`): omitted is unchanged, an explicit null
 * clears it back to the runner's default, so this form leaves them out until it has the fields.
 * The GPU follows the same rule: sent only when the admin changed it (a create sends
 * one that is not "none"), so an ordinary save never re-asks the runner for a GPU it lost.
 * Create and edit send the same
 * shape: the server replaces `tools` whole on a PATCH, so an edit sends
 * the complete definition, never a diff. Rows map 1:1 to the body's lists,
 * so a refusal's `packages[2]` / `tools[1]` index is the draft's own. */
// The helper files are edited on their own card (and API), never sent by this form: a save of the
// form leaves them alone.
export function environmentBodyOf(
  draft: EnvironmentDraft,
  stored?: EnvironmentDraft
): Required<
  Omit<
    ExecutionEnvironmentCreate,
    "name" | "runner_id" | "cpus" | "memory_mib" | "work_mib" | "gpu" | "helper_files" | "settings"
  >
> &
  EnvironmentSizeBody & { gpu?: EnvironmentGpu } {
  // The sandbox size is sent only when the admin touched it: against the
  // draft as stored (an edit), a changed field is a number, or null once cleared; with none (a
  // create) only a field that holds a value. An ordinary save carries no size.
  const sizes = environmentSizeBodyOf(draft, stored ?? environmentSizeDraftOf({}));
  const gpu = draft.gpu !== (stored?.gpu ?? "none") ? { gpu: draft.gpu } : {};
  return {
    ...sizes,
    ...gpu,
    display_name: draft.displayName.trim(),
    enabled: draft.enabled,
    base_image: draft.baseImage,
    packages: draft.packages.map((p) => p.value),
    python_enabled: draft.pythonEnabled,
    node_enabled: draft.nodeEnabled,
    pip_packages: draft.pipPackages.map((p) => p.value),
    npm_packages: draft.npmPackages.map((p) => p.value),
    allow_install_scripts: draft.allowInstallScripts,
    files: draft.files.map(fileBodyOf),
    daemons: draft.daemons.map(daemonBodyOf),
    internet_access: draft.internetAccess,
    // What was typed, one entry per row (so a refusal's index is the admin's own row); the server
    // canonicalises. null is the whole public web (and, on an edit, removes a list).
    network_allowlist:
      draft.internetAccess && draft.sitesOnly ? draft.sites.map((s) => s.value.trim()) : null,
    exec_tool_enabled: draft.execToolEnabled && !draftTakesSecrets(draft),
    idle_timeout_seconds: Number(draft.idleTimeout),
    max_lifetime_seconds: Number(draft.maxLifetime),
    max_instances: Number(draft.maxInstances),
    helper_max_count: Number(draft.helperMaxCount),
    helper_max_bytes: Number(draft.helperMaxBytes),
    stream_max_fps: Number(draft.streamMaxFps),
    stream_max_frame_bytes: Number(draft.streamMaxFrameBytes),
    tools: draft.tools.map((t) => ({
      name: t.name,
      description: t.description,
      input_schema: buildInputSchema(t),
      argv_template: t.argv.map(argvItemOf),
      timeout_seconds: Number(t.timeout),
      read_only: t.readOnly,
      destructive: t.destructive,
      live_view: t.liveView,
    })),
  };
}

// ── A server refusal, placed ─────────────────────────────────────────────

const REFUSAL_CODES: readonly ExecutionEnvironmentRefusal["code"][] = [
  "display_name_blank",
  "name_blank",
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
  "python_disabled_with_packages",
  "node_disabled_with_packages",
  "file_url_invalid",
  "file_url_duplicate",
  "file_unpack_invalid",
  "file_strip_invalid",
  "file_sha256_invalid",
  "file_path_invalid",
  "file_path_duplicate",
  "too_many_files",
  "idle_timeout_out_of_range",
  "max_lifetime_out_of_range",
  "idle_timeout_exceeds_lifetime",
  "max_instances_out_of_range",
  "helper_max_count_out_of_range",
  "helper_max_bytes_out_of_range",
  "stream_max_fps_out_of_range",
  "stream_max_frame_bytes_out_of_range",
  "network_allowlist_empty",
  "too_many_network_allowlist_entries",
  "network_allowlist_invalid",
  "network_allowlist_without_internet",
  "too_many_tools",
  "tool_name_invalid",
  "tool_name_reserved",
  "tool_name_duplicate",
  "input_schema_invalid",
  "input_schema_property_invalid",
  "argv_template_invalid",
  "argv_program_templated",
  "argv_placeholder_unknown",
  "argv_parameter_unused",
  "argv_group_invalid",
  "argv_group_condition_unknown",
  "argv_group_condition_required",
  "argv_boolean_placeholder",
  "input_schema_value_leading_dash",
  "tool_timeout_out_of_range",
  "tool_hints_conflict",
];

/** The refusals of a size against its runner, raised by the runner
 * service rather than the definition's own validator, so not in the generated code list. */
const SIZE_REFUSAL_CODES: readonly string[] = [
  "size_exceeds_runner",
  "size_out_of_range",
  "work_space_too_large",
];

const TOP_FIELDS = new Set([
  "display_name",
  "base_image",
  "packages",
  "pip_packages",
  "npm_packages",
  "files",
  "idle_timeout_seconds",
  "max_lifetime_seconds",
  "max_instances",
  "helper_max_count",
  "helper_max_bytes",
  "stream_max_fps",
  "stream_max_frame_bytes",
  "cpus",
  "memory_mib",
  "work_mib",
  "gpu",
  "network_allowlist",
  "tools",
]);
const TOOL_FIELDS = new Set([
  "name",
  "input_schema",
  "argv_template",
  "timeout_seconds",
  "read_only",
]);

/** Where a refusal's `field` path lands in the form, or null when the form
 * has no input for it (an index past the draft's rows, a parameter the
 * draft does not have, a path the form never sends such as `name`). */
export function formPathOf(field: string, draft: EnvironmentDraft): string | null {
  if (TOP_FIELDS.has(field)) return field;
  const pkg = /^packages\[(\d+)\]$/.exec(field);
  if (pkg) return Number(pkg[1]) < draft.packages.length ? field : null;
  const pip = /^pip_packages\[(\d+)\]$/.exec(field);
  if (pip) return Number(pip[1]) < draft.pipPackages.length ? field : null;
  const site = /^network_allowlist\[(\d+)\]$/.exec(field);
  if (site) return Number(site[1]) < draft.sites.length ? field : null;
  const npm = /^npm_packages\[(\d+)\]$/.exec(field);
  if (npm) return Number(npm[1]) < draft.npmPackages.length ? field : null;
  const file = /^files\[(\d+)\]\.(url|sha256|path|unpack|strip_components)$/.exec(field);
  if (file) return Number(file[1]) < draft.files.length ? field : null;
  if (field === "daemons" || field.startsWith("daemons[") || field.startsWith("daemons.")) {
    return daemonFormPathOf(field, draft.daemons);
  }
  const tool = /^tools\[(\d+)\]\.(.+)$/.exec(field);
  if (!tool) return null;
  const i = Number(tool[1]);
  const t = draft.tools[i];
  if (!t) return null;
  const rest = tool[2];
  if (TOOL_FIELDS.has(rest)) return field;
  const token = /^argv_template\[(\d+)\](?:\.when|\.tokens\[(\d+)\])?$/.exec(rest);
  if (token) {
    const item = t.argv[Number(token[1])];
    if (!item) return null;
    if (rest.endsWith(".when")) return isGroupDraft(item) ? field : null;
    if (token[2] === undefined) return field;
    return isGroupDraft(item) && Number(token[2]) < item.tokens.length ? field : null;
  }
  const prop = /^input_schema\.properties\.(.+)$/.exec(rest);
  if (prop) {
    const j = t.params.findIndex((p) => p.name === prop[1]);
    return j === -1 ? null : paramPath(i, j);
  }
  return null;
}

/** A failed save's structured refusal — a 422 whose `detail` is an OBJECT
 * `ExecutionEnvironmentRefusal {code, field, message}` with a known code
 * and a field the form can show — as an inline error under that input, or
 * null for anything else. Told apart from FastAPI's list-shaped 422 by
 * shape, never by text (the pattern, `lib/retrySettings.ts`). The
 * code decides recognition; the server's `message` is the text shown,
 * since it names the offending value. */
export function environmentRefusalOf(
  e: unknown,
  draft: EnvironmentDraft
): EnvironmentErrors | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const { code, field, message } = detail as { code?: unknown; field?: unknown; message?: unknown };
  if (typeof code !== "string") return null;
  if (
    !(REFUSAL_CODES as readonly string[]).includes(code) &&
    !SIZE_REFUSAL_CODES.includes(code) &&
    !GPU_REFUSAL_CODES.includes(code)
  ) {
    return null;
  }
  if (typeof field !== "string" || typeof message !== "string" || !message) return null;
  const path = formPathOf(field, draft);
  return path ? { [path]: message } : null;
}

/** Any other 422: FastAPI's own list-shaped one, or an object `detail`
 * `environmentRefusalOf` does not recognise. One generic line. */
export function isUnreadable422(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 422 && detail !== null && typeof detail === "object";
}

/** The one wording of an unreadable 422 on the environment form. */
export const ENVIRONMENT_VALIDATION_TEXT =
  "The server could not accept this definition. Check the fields and try again.";

/** "1 package" / "3 tools". */
export function countLabel(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}
