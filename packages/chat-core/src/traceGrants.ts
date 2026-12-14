/**
 * Merge a granted `rbac_check` into the trace row it authorises.
 *
 * A granted check says nothing the row it authorises does not already imply,
 * so the detailed view folds it into that row as a green check mark instead of
 * giving it a line of its own. A pure module (no React) shared by the web
 * (`@collhive/chat-ui`) and mobile TracePanels.
 *
 * Pairing is by identity, never adjacency — the emitters write the two events
 * in different orders (backend/agents/groups/base.py: the call row, then its
 * grant; backend/agents/supervisor.py: the persona grant, then `group_routed`):
 *   - tool grant `{persona_name, mcp_tool}`  -> nearest EARLIER unpaired
 *     `tool_selected` with the same `mcp_tool` and `persona_name`;
 *   - skill grant `{skill_name}`             -> nearest EARLIER unpaired
 *     `skill_selected` with the same `skill_name`;
 *   - persona grant `{persona_name}`         -> nearest LATER unpaired
 *     `group_routed` with the same `persona_name`.
 * A grant with no partner stays a row of its own; a denied check always does.
 */
import type { TraceEventFrame } from "@collhive/types";

export interface TraceRow {
  event: TraceEventFrame;
  /** True when a granted `rbac_check` was merged into this row. */
  accessGranted: boolean;
  /** The folded grant event, so a per-row copy can still include it. */
  grant?: TraceEventFrame;
}

type Fields = { skill_name?: unknown; mcp_tool?: unknown; persona_name?: unknown };

export const ACCESS_GRANTED_LABEL = "Access granted";

export function mergeGrantedChecks(events: TraceEventFrame[]): TraceRow[] {
  const paired = new Map<number, TraceEventFrame>(); // row index -> the grant folded into it
  const merged = new Set<number>(); // indexes of grants folded into a row

  const fields = (i: number) => events[i].payload as unknown as Fields;
  const isFree = (i: number, type: string) => events[i].event_type === type && !paired.has(i);

  events.forEach((e, i) => {
    if (e.event_type !== "rbac_check") return;
    const p = fields(i) as Fields & { granted?: unknown };
    if (p.granted !== true) return;

    let partner = -1;
    if (p.skill_name != null) {
      for (let j = i - 1; j >= 0 && partner < 0; j--) {
        if (isFree(j, "skill_selected") && fields(j).skill_name === p.skill_name) partner = j;
      }
    } else if (p.mcp_tool != null) {
      for (let j = i - 1; j >= 0 && partner < 0; j--) {
        if (
          isFree(j, "tool_selected") &&
          fields(j).mcp_tool === p.mcp_tool &&
          fields(j).persona_name === p.persona_name
        ) {
          partner = j;
        }
      }
    } else if (p.persona_name != null) {
      for (let j = i + 1; j < events.length && partner < 0; j++) {
        if (isFree(j, "group_routed") && fields(j).persona_name === p.persona_name) partner = j;
      }
    }
    if (partner >= 0) {
      paired.set(partner, e);
      merged.add(i);
    }
  });

  const rows: TraceRow[] = [];
  events.forEach((event, i) => {
    if (merged.has(i)) return;
    rows.push({ event, accessGranted: paired.has(i), grant: paired.get(i) });
  });
  return rows;
}
