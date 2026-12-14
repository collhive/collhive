import type { Turn } from "@collhive/chat-core";
import { environmentLine } from "@collhive/chat-core";

interface Props {
  turn: Turn;
}

/**
 * "Starting «Blender» environment…" while a sandbox start
 * waits, one muted line per environment; a failed start becomes a short
 * error note until the turn ends. Whatever the Detailed view setting.
 *
 * The region is a polite live region that exists for the whole of a pending
 * turn, empty until a frame arrives, so a start is announced once when its
 * line is added and a failure once when its line changes — and a reloaded
 * conversation, which carries no start, announces nothing.
 */
export default function EnvironmentStartLines({ turn }: Props) {
  if (turn.status !== "pending") return null;
  return (
    <div data-testid="environment-start-lines" aria-live="polite">
      {(turn.environmentStarts ?? []).map((start) => (
        <div
          key={start.key}
          data-testid="environment-start-line"
          data-state={start.state}
          style={{
            fontSize: 12,
            color: "var(--color-text-secondary)",
            fontStyle: "italic",
            marginTop: 4,
          }}
        >
          {environmentLine(start)}
        </div>
      ))}
    </div>
  );
}
