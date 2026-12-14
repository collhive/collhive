import type { ServiceLaunch, ServiceResponse } from "@collhive/types";
import { nextKey } from "@/lib/executionEnvironments";

/**
 * The launch spec of a service that runs an existing stdio MCP server, as
 * the Code tab's form edits it. The server is authoritative (`backend/environments/
 * stdio_mcp_spec.py` validates at save and stores the canonical form); this module only
 * turns the response's parsed `launch` into a form and a form into the YAML the save sends.
 * The browser has no YAML parser: YAML is a superset of JSON, so every scalar is written
 * with `JSON.stringify` and the server re-reads (and re-writes canonically) what it gets.
 *
 * Values are TEMPLATES. A credential placeholder (`{{ credential.value }}`) is shown as
 * that text; no value of a credential or a secret is ever in the page.
 */

/** The closed placeholder set (decision 2026-11-03). `secrets.NAME` takes a secret's name. */
export const FIXED_PLACEHOLDERS: readonly { template: string; label: string }[] = [
  { template: "{{ credential.value }}", label: "The employee's own credential" },
  {
    template: "{{ credential.username }}",
    label: "Their username (username and password sign-in)",
  },
  {
    template: "{{ credential.password }}",
    label: "Their password (username and password sign-in)",
  },
  { template: "{{ oauth_token }}", label: "Their connected account's access token" },
  { template: "{{ user.id }}", label: "Their user id" },
  { template: "{{ user.email }}", label: "Their email address" },
];

export const CONFIG_FILE_PLACEHOLDER = "{{ config_file }}";
export const SECRET_PLACEHOLDER_PREFIX = "secrets.";
export const DEFAULT_CONFIG_FILENAME = "config";

/** `{{ secrets.NAME }}` for a secret set on the Secrets tab. */
export function secretPlaceholder(name: string): string {
  return `{{ ${SECRET_PLACEHOLDER_PREFIX}${name} }}`;
}

export interface LaunchRow {
  key: string;
  value: string;
  /** Came from the stored spec: kept even when empty (a blank row just added is not). */
  stored?: boolean;
}

export interface EnvRow {
  key: string;
  name: string;
  value: string;
}

export interface ConfigFileDraft {
  template: string;
  filename: string;
  /** How the server learns the path: an environment variable, or `{{ config_file }}` in the command. */
  pathMode: "env" | "arg";
  envName: string;
}

export interface LaunchForm {
  pkg: string;
  program: string;
  args: LaunchRow[];
  env: EnvRow[];
  configFile: ConfigFileDraft | null;
}

function row(value: string): LaunchRow {
  return { key: nextKey("launch"), value };
}

export function emptyEnvRow(): EnvRow {
  return { key: nextKey("env"), name: "", value: "" };
}

export function emptyArgRow(): LaunchRow {
  return row("");
}

export function emptyConfigFile(): ConfigFileDraft {
  return { template: "", filename: DEFAULT_CONFIG_FILENAME, pathMode: "env", envName: "" };
}

/** The form for a service's parsed spec; an empty form when it has none. */
export function launchFormOf(launch: ServiceLaunch | null | undefined): LaunchForm {
  if (!launch) return { pkg: "", program: "", args: [], env: [], configFile: null };
  const [program = "", ...args] = launch.command;
  const config = launch.config_file;
  return {
    pkg: launch.package,
    program,
    args: args.map((value) => ({ ...row(value), stored: true })),
    env: Object.entries(launch.env ?? {}).map(([name, value]) => ({
      key: nextKey("env"),
      name,
      value,
    })),
    configFile: config
      ? {
          template: config.template,
          filename: config.filename,
          pathMode: config.arg_placeholder ? "arg" : "env",
          envName: config.path_in_env ?? "",
        }
      : null,
  };
}

const q = (text: string) => JSON.stringify(text);

/** The YAML a save sends for *form* (JSON-style scalars; the server writes the canonical form). */
export function launchYamlOf(form: LaunchForm): string {
  const lines = [`package: ${q(form.pkg.trim())}`];
  const command = [
    form.program.trim(),
    ...form.args.filter((a) => a.stored || a.value !== "").map((a) => a.value),
  ];
  lines.push(`command: [${command.map(q).join(", ")}]`);
  const env = form.env.filter((r) => r.name.trim() !== "");
  if (env.length > 0) {
    lines.push("env:");
    for (const r of env) lines.push(`  ${q(r.name.trim())}: ${q(r.value)}`);
  }
  const config = form.configFile;
  if (config) {
    lines.push("config_file:");
    lines.push(`  template: ${q(config.template)}`);
    if (config.filename.trim() && config.filename.trim() !== DEFAULT_CONFIG_FILENAME) {
      lines.push(`  filename: ${q(config.filename.trim())}`);
    }
    lines.push(
      config.pathMode === "env"
        ? `  path_in: {"env": ${q(config.envName.trim())}}`
        : '  path_in: {"arg_placeholder": true}'
    );
  }
  return `${lines.join("\n")}\n`;
}

/**
 * The text the editor starts from, and the baseline "unsaved changes" compares with. A stdio
 * MCP service's stored source is the server's canonical YAML, which the form cannot reproduce
 * character for character, so its editable text is the form's own YAML of the stored spec.
 */
export function editableSource(service: ServiceResponse): string {
  if (service.runtime !== "stdio_mcp" || !service.launch) return service.source;
  return launchYamlOf(launchFormOf(service.launch));
}

/** Where a server refusal's `field` belongs in the form. */
export type LaunchFieldPlace =
  | { part: "package" }
  | { part: "program" }
  | { part: "arg"; index: number }
  | { part: "env"; name: string | null }
  | { part: "configFile" }
  | { part: "other" };

export function launchFieldPlace(field: string | null | undefined): LaunchFieldPlace {
  if (!field) return { part: "other" };
  const key = field.startsWith("source.") ? field.slice("source.".length) : field;
  if (key === "package") return { part: "package" };
  if (key === "command[0]" || key === "command") return { part: "program" };
  const command = /^command\[(\d+)\]$/.exec(key);
  if (command) return { part: "arg", index: Number(command[1]) - 1 };
  if (key === "env") return { part: "env", name: null };
  if (key.startsWith("env.")) return { part: "env", name: key.slice("env.".length) };
  if (key.startsWith("config_file")) return { part: "configFile" };
  return { part: "other" };
}

/**
 * A server refusal (`{<field>: message}`, as `serviceRefusalOf` returns it) placed on the
 * form: `package`, `program`, `arg:<i>`, `env`, `env:<NAME>`, `config_file`; whatever has no
 * place in the form (a refusal about the whole spec) is returned as `other`.
 */
export function launchErrorsOf(errors: Record<string, string>): {
  form: Record<string, string>;
  other: string | null;
} {
  const form: Record<string, string> = {};
  const others: string[] = [];
  for (const [field, message] of Object.entries(errors)) {
    const place = launchFieldPlace(field === "_form" || field === "source" ? null : field);
    switch (place.part) {
      case "package":
      case "program":
      case "configFile":
        form[place.part === "configFile" ? "config_file" : place.part] = message;
        break;
      case "arg":
        form[`arg:${place.index}`] = message;
        break;
      case "env":
        form[place.name ? `env:${place.name}` : "env"] = message;
        break;
      default:
        others.push(message);
    }
  }
  return { form, other: others.length > 0 ? others.join(" ") : null };
}

const SECRET_REF_RE = /\{\{\s*secrets\.([A-Z][A-Z0-9_]{0,63})\s*\}\}/g;

/** The secret names a service's spec uses or still misses: what the placeholder picker offers. */
export function secretNamesOf(service: ServiceResponse): string[] {
  const names = new Set(service.missing_secrets ?? []);
  const texts = [
    ...Object.values(service.launch?.env ?? {}),
    service.launch?.config_file?.template ?? "",
  ];
  for (const text of texts) {
    for (const match of text.matchAll(SECRET_REF_RE)) names.add(match[1]);
  }
  return [...names].sort();
}
