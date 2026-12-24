import type { DetailLevelRequest } from "@collhive/types";

/** The answer detail level (`null` = not set), as the API carries it. */
export type DetailLevel = DetailLevelRequest["detail_level"];

/** The choices of a detail-level select, after "Not set". */
export const DETAIL_LEVELS: { value: NonNullable<DetailLevel>; label: string }[] = [
  { value: "plain", label: "Plain" },
  { value: "balanced", label: "Balanced" },
  { value: "technical", label: "Technical" },
];

/** "Plain" / "Balanced" / "Technical", or "Not set". */
export function detailLevelLabel(level: DetailLevel | undefined): string {
  return DETAIL_LEVELS.find((l) => l.value === level)?.label ?? "Not set";
}
