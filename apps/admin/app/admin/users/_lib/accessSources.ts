import type { AccessSourceOut } from "@collhive/types";

/** The sources that are a group (a part with only a direct source, or none, has none). */
export function groupSourcesOf(sources: readonly AccessSourceOut[] | undefined): AccessSourceOut[] {
  return (sources ?? []).filter((s) => s.kind === "group");
}

/** True when at least one of the sources is a group. */
export function hasGroupSource(sources: readonly AccessSourceOut[] | undefined): boolean {
  return groupSourcesOf(sources).length > 0;
}
