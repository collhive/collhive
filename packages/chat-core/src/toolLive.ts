import type { ToolLiveFrame } from "@collhive/types";
import type { ToolLive } from "./types";

/**
 * A running tool call's live view: the turn's list of calls that may show one, from the
 * `tool_live` frames. Live state only (never stored, never replayed on a resync), so a
 * reload or a reconnect during a call shows no live view for that call.
 */

/** Add a call's live view (a repeated frame for the same call replaces it). */
export function applyToolLive(
  current: ToolLive[] | undefined,
  frame: Pick<
    ToolLiveFrame,
    "call_id" | "tool" | "server_id" | "server_kind" | "max_fps" | "kinds" | "handle"
  >
): ToolLive[] | undefined {
  if (!frame.call_id || !frame.handle) return current;
  const entry: ToolLive = {
    callId: frame.call_id,
    tool: frame.tool,
    serverId: frame.server_id,
    serverKind: frame.server_kind,
    maxFps: frame.max_fps,
    kinds: frame.kinds,
    handle: frame.handle,
  };
  const list = current ?? [];
  return list.some((e) => e.callId === entry.callId)
    ? list.map((e) => (e.callId === entry.callId ? entry : e))
    : [...list, entry];
}

/** Drop a call's live view (its call ended). */
export function endToolLive(
  current: ToolLive[] | undefined,
  callId: string
): ToolLive[] | undefined {
  if (!current?.some((e) => e.callId === callId)) return current;
  const next = current.filter((e) => e.callId !== callId);
  return next.length ? next : undefined;
}

/** The trace rows that end a call's live view: they carry the call's id. */
export const LIVE_VIEW_END_EVENTS: readonly string[] = ["service_call", "environment_live_view"];

/**
 * The call (every call when no id is given) is over: mark the entries as ending instead of
 * dropping them, so a view can finish (announce its final line) before the turn lets it go.
 */
export function markToolLiveEnding(
  current: ToolLive[] | undefined,
  callId?: string
): ToolLive[] | undefined {
  if (!current?.some((e) => !e.ending && (callId === undefined || e.callId === callId))) {
    return current;
  }
  return current.map((e) =>
    callId === undefined || e.callId === callId ? { ...e, ending: true } : e
  );
}
