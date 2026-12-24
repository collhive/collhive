import type { ProgressFrame } from "@collhive/types";
import type { Turn, TurnProgress } from "./types";

/** The closed set of kinds the server sends (`ProgressFrame["kind"]`). */
const KINDS: ReadonlySet<string> = new Set<NonNullable<ProgressFrame["kind"]>>([
  "routing",
  "thinking",
  "using_tool",
  "reading_results",
  "consulting",
  "routing_next",
]);

/**
 * A `progress` frame's payload (the frame itself, or the `progress` object of a
 * `turn_state` frame) as the turn keeps it. A kind this client does not know
 * (a newer server) is ignored, so the line stays on what it showed - never a
 * blank or a raw code.
 */
export function progressFromWire(
  raw:
    | {
        kind?: string | null;
        server_name?: string | null;
        persona_name?: string | null;
      }
    | null
    | undefined
): TurnProgress | undefined {
  if (!raw || typeof raw.kind !== "string" || !KINDS.has(raw.kind)) return undefined;
  return {
    kind: raw.kind as TurnProgress["kind"],
    ...(raw.server_name ? { serverName: raw.server_name } : {}),
    ...(raw.persona_name ? { personaName: raw.persona_name } : {}),
  };
}

/**
 * The compact bubble's running line, one copy for web, desktop and
 * mobile. It replaces the static "{app} is working…" fallback while a turn
 * runs (standard view); the generic wording stays as the starting state and
 * names the configured app.
 *
 * The wording is the client's; the `progress` frame carries only a closed kind
 * and a display name the trace would show this user (a server's or a
 * persona's). It is deliberately not `describeEvent` (the technical Detailed
 * view vocabulary) and is never shown with Detailed view on.
 */
export function describeProgress(
  progress: TurnProgress | undefined,
  appDisplayName: string
): string {
  switch (progress?.kind) {
    case "routing":
      return "Choosing who should answer…";
    case "routing_next":
      return "Choosing the next persona…";
    case "thinking":
      return "Thinking…";
    case "using_tool":
      return progress.serverName ? `Using ${progress.serverName}…` : "Using a tool…";
    case "reading_results":
      return "Reading the results…";
    case "consulting":
      return progress.personaName ? `Asking ${progress.personaName}…` : "Asking another persona…";
    default:
      return `${appDisplayName} is working…`;
  }
}

/**
 * True while a line that says more than the progress line is on screen: the
 * model's recovery ("Model busy - retrying...", "Switched to the backup model")
 * or a sandbox start ("Starting the environment..."). The running line, generic
 * wording included, gives way to them.
 */
export function hasMoreSpecificLine(turn: Pick<Turn, "recovery" | "environmentStarts">): boolean {
  return Boolean(turn.recovery) || (turn.environmentStarts ?? []).length > 0;
}
