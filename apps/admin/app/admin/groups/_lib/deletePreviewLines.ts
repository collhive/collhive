import type { AdminGroupDeletePreview } from "@collhive/types";

function count(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** "1 loses" / "3 lose" — the verb agrees with the number. */
function lose(n: number): string {
  return n === 1 ? "1 loses" : `${n} lose`;
}

/**
 * What deleting a group takes away from its members, as short plain
 * sentences: "12 members, 3 inactive.", "4 lose the Finance
 * persona.", "2 lose admin." Only what would actually change is listed.
 */
export function deletePreviewLines(p: AdminGroupDeletePreview): string[] {
  const lines: string[] = [];
  if (p.member_count === 0) {
    lines.push("It has no members.");
  } else {
    lines.push(
      p.inactive_member_count > 0
        ? `${count(p.member_count, "member", "members")}, ${p.inactive_member_count} inactive.`
        : `${count(p.member_count, "member", "members")}.`
    );
  }
  for (const loss of p.personas_lost) {
    lines.push(`${lose(loss.members_losing)} the ${loss.name} persona.`);
  }
  // `profile_changed_members` includes the removed ones, so the others are the difference.
  if (p.profile_removed_members > 0) {
    lines.push(
      `${p.profile_removed_members} ${
        p.profile_removed_members === 1 ? "is" : "are"
      } left with no security profile (not narrowed).`
    );
  }
  const switched = p.profile_changed_members - p.profile_removed_members;
  if (switched > 0) {
    lines.push(`${switched} ${switched === 1 ? "gets" : "get"} a different security profile.`);
  }
  if (p.debug_lost_members > 0) lines.push(`${lose(p.debug_lost_members)} DEBUG.`);
  if (p.usage_visibility_reduced_members > 0) {
    lines.push(
      `${p.usage_visibility_reduced_members} ${
        p.usage_visibility_reduced_members === 1 ? "sees" : "see"
      } less usage.`
    );
  }
  if (p.detail_level_changed_members > 0) {
    lines.push(
      `${p.detail_level_changed_members} ${
        p.detail_level_changed_members === 1 ? "gets" : "get"
      } a different answer detail level.`
    );
  }
  if (p.admin_lost_members > 0) lines.push(`${lose(p.admin_lost_members)} admin.`);
  return lines;
}
