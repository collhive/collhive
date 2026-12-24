"use client";

import type { AdminGroupListItem } from "@collhive/types";
import { Pill } from "../../_components/Pill";
import { detailLevelLabel } from "../../_lib/detailLevel";

/** "Show usage: model, tokens and cost" for the boxes a group has on; null when none is. */
function usageLabel(usage: AdminGroupListItem["usage"]): string | null {
  const on = [usage.model && "model", usage.tokens && "tokens", usage.cost && "cost"].filter(
    (x): x is string => Boolean(x)
  );
  if (on.length === 0) return null;
  const list = on.length === 1 ? on[0] : `${on.slice(0, -1).join(", ")} and ${on[on.length - 1]}`;
  return `Show usage: ${list}`;
}

/** What a group sets for its members, as pills: profile, DEBUG, Show usage, answer detail level, admin. A group that sets nothing shows "No settings". */
export function GroupBadges({ group }: { group: AdminGroupListItem }) {
  const usage = usageLabel(group.usage);
  const pills = [
    group.security_profile_name ? (
      <Pill key="profile" variant="accent-outline">
        Profile: {group.security_profile_name}
      </Pill>
    ) : null,
    group.debug_enabled ? (
      <Pill key="debug" variant="muted">
        DEBUG
      </Pill>
    ) : null,
    usage ? (
      <Pill key="usage" variant="muted">
        {usage}
      </Pill>
    ) : null,
    group.detail_level ? (
      <Pill key="detail-level" variant="muted">
        Detail: {detailLevelLabel(group.detail_level)}
      </Pill>
    ) : null,
    group.members_are_admins ? (
      <Pill key="admin" variant="warn">
        Members are admins
      </Pill>
    ) : null,
  ].filter(Boolean);
  if (pills.length === 0) {
    return (
      <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        No settings
      </span>
    );
  }
  return <div className="flex flex-wrap gap-1">{pills}</div>;
}
