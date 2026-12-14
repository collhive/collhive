import type { DefinitionSourceResponse, SourceDefinition } from "@collhive/types";
import { definitionRefusalOf } from "@/lib/definitions";

/**
 * Pure helpers behind Admin -> System -> Definition sources. The server is
 * authoritative; these only place its answers on the form's fields.
 */

export interface SourceFormErrors {
  name?: string;
  url?: string;
  token?: string;
  general?: string;
}

/** The refusal of a create / edit / token call as errors on the field it names. A taken name
 * (409) lands on the name field. */
export function sourceFormErrors(e: unknown, fallback: string): SourceFormErrors {
  if (e && typeof e === "object") {
    const { status, detail } = e as { status?: unknown; detail?: unknown };
    if (status === 409 && detail && typeof detail === "object") {
      return { name: "A source with that name already exists. Choose another name." };
    }
  }
  const refusal = definitionRefusalOf(e);
  if (!refusal) {
    const message = e instanceof Error && e.message ? e.message : fallback;
    return { general: message };
  }
  if (refusal.field === "display_name") return { name: refusal.message };
  if (refusal.field === "base_url") return { url: refusal.message };
  if (refusal.field === "token") return { token: refusal.message };
  return { general: refusal.message };
}

/** "Not fetched yet", the error of the last fetch, or how many definitions it holds. */
export function sourceFetchSummary(source: DefinitionSourceResponse): string {
  if (source.fetch_error) return source.fetch_error;
  if (!source.fetched_at) return "Not fetched yet";
  const count = source.definition_count ?? 0;
  return `${count} ${count === 1 ? "definition" : "definitions"}`;
}

/** Why this CollHive cannot run a version: the one text for both reasons the server gives. */
export const INCOMPATIBLE_VERSION_REASON = "Needs a newer CollHive";

export const START_DISABLED_SOURCE = "Enable the source to start from its definitions.";
export const START_DISABLED_NO_VERSION = "No version of this definition runs on this CollHive.";

/** The newest version of a source's definition that this CollHive can run (versions arrive newest
 * first), or null. */
export function newestRunnableVersion(definition: SourceDefinition): string | null {
  return definition.versions.find((v) => v.compatible)?.version ?? null;
}

/** Why "Start from this definition" is unavailable, or null when it is. */
export function startBlockedReason(sourceEnabled: boolean, definition: SourceDefinition) {
  if (!sourceEnabled) return START_DISABLED_SOURCE;
  if (!newestRunnableVersion(definition)) return START_DISABLED_NO_VERSION;
  return null;
}

/** The list page whose "Start from a definition" panel opens on this definition: the `start`
 * query parameter is `<source id>:<definition id>`. */
export function startFromDefinitionRoute(sourceId: string, definition: SourceDefinition): string {
  const page = definition.kind === "service" ? "services" : "environments";
  return `/admin/tools/${page}?start=${encodeURIComponent(`${sourceId}:${definition.id}`)}`;
}

/** The `start` query parameter back into its two ids, or null when absent or malformed. */
export function parseStartParam(
  raw: string | null
): { sourceId: string; definitionId: string } | null {
  if (!raw) return null;
  const at = raw.indexOf(":");
  if (at <= 0 || at === raw.length - 1) return null;
  return { sourceId: raw.slice(0, at), definitionId: raw.slice(at + 1) };
}
