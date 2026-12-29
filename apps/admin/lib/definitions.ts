import type { DefinitionPreviewResponse } from "@collhive/types";

/**
 * Pure helpers behind the admin "Import definition" / "Export definition" flows
 * The server is authoritative (`backend/services/definitions.py`);
 * these only place its answers: the structured refusal a 422 carries, the taken-name
 * 409, the id a download suggests, and the lines of "what it needs".
 */

export const DEFAULT_EXPORT_VERSION = "1.0.0";
const DEFINITION_ID_MAX_LENGTH = 63;

export interface DefinitionRefusalShape {
  code: string;
  field: string | null;
  message: string;
}

/** The `{code, field, message}` a 422 carries (any code: it is the definition's own, or a
 * create validator's), or null for anything else. Recognised by shape, never by text. */
export function definitionRefusalOf(e: unknown): DefinitionRefusalShape | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const { code, field, message } = detail as { code?: unknown; field?: unknown; message?: unknown };
  if (typeof code !== "string" || typeof message !== "string" || !message) return null;
  if (field !== undefined && field !== null && typeof field !== "string") return null;
  return { code, field: field ?? null, message };
}

/** Whether an import failed because the display name is taken (409): the panel stays open and
 * asks for another. */
export function isDisplayNameTaken(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return (
    status === 409 &&
    !!detail &&
    typeof detail === "object" &&
    (detail as { code?: unknown }).code === "display_name_taken"
  );
}

/** The sentence for a failed preview, import or export: the refusal (with the path it names),
 * else the server's string `detail`, else the fallback. */
export function definitionErrorText(e: unknown, fallback: string): string {
  const refusal = definitionRefusalOf(e);
  // A size refusal names the record and the runner in its own words; a field prefix would
  // put "memory_mib:" in front of «Name».
  if (refusal?.code === "size_exceeds_runner") return refusal.message;
  if (refusal) return refusal.field ? `${refusal.field}: ${refusal.message}` : refusal.message;
  if (e && typeof e === "object" && "detail" in e) {
    const detail = (e as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
  }
  return e instanceof Error && e.message ? e.message : fallback;
}

/** A definition id generated from a display name (the server's `slug_of`): lower-case letters,
 * digits and hyphens. Generated, never stored. */
export function suggestDefinitionId(displayName: string, fallback: string): string {
  const slug = displayName
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, DEFINITION_ID_MAX_LENGTH)
    .replace(/-+$/g, "");
  return slug || fallback;
}

/** The destination of a freshly imported record. */
export function importedRecordRoute(kind: string, serverId: string): string {
  return kind === "service"
    ? `/admin/tools/services/${serverId}`
    : `/admin/tools/environments/${serverId}`;
}

/** "12 B", "3.4 KiB". */
export function fileSizeLabel(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KiB`;
}

export function shortHash(sha256: string): string {
  return sha256.slice(0, 12);
}

const AUTH_LABEL: Record<string, string> = {
  none: "No sign-in",
  static_api_key: "A credential",
  oauth: "OAuth sign-in (you enter the client id and secret after the import)",
};

function authLabel(authType: string | null | undefined, scope: string | null | undefined) {
  const type = authType ?? "none";
  if (type === "static_api_key") {
    return scope === "shared"
      ? "One shared credential for every employee"
      : "Each employee's own credential";
  }
  return AUTH_LABEL[type] ?? type;
}

export interface NeedLine {
  label: string;
  value: string;
}

/** "What it needs", as label/value rows; a row with nothing to say is left out. */
export function needLines(preview: DefinitionPreviewResponse): NeedLine[] {
  const { needs } = preview;
  const lines: NeedLine[] = [];
  const list = (label: string, values: string[] | undefined) => {
    if (values?.length) lines.push({ label, value: values.join(", ") });
  };
  const network = needs.network_allowlist ?? [];
  list("Debian packages", needs.packages);
  list("Python packages", needs.pip_packages);
  list("npm packages", needs.npm_packages);
  if (needs.allow_install_scripts) {
    lines.push({ label: "Install scripts", value: "Package install scripts run during the build" });
  }
  if (preview.kind === "service") {
    lines.push({
      label: "Network",
      value:
        needs.network_access === "public_web"
          ? "Any public website"
          : network.length
            ? network.join(", ")
            : "No network",
    });
    lines.push({
      label: "Sign-in",
      value: authLabel(needs.auth_type, needs.credential_scope),
    });
    list("Secrets to set", needs.secrets);
    lines.push({ label: "Tools", value: "Read from the code after the build" });
  } else {
    const sites = needs.network_allowlist ?? [];
    lines.push({
      label: "Internet",
      value: !needs.internet_access
        ? "None"
        : sites.length
          ? `Only ${sites.join(", ")}`
          : "Allowed",
    });
    list("Declared tools", needs.tools);
    list("Background processes", needs.daemons);
  }
  return lines;
}

/** Hands a blob to the browser as a download. */
export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}
