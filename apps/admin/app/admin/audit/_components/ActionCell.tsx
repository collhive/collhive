import type { AuditEventResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";

/**
 * The Audit Log's "Action" cell: the skill when the turn used one,
 * else the persona it ran as (`skill_group`), else "—". A failed turn adds its
 * error code as a red second line (every failed row, not only one that failed
 * before the Supervisor returned), then the tool's name. An Answer check's row (it names the
 * answer it reviewed, `answer_check_message_id`) carries an "Answer check" pill: it is a
 * reviewer's call, not a turn. A prompt improvement's row (`prompt_improvement`, which holds no
 * text of the draft) carries a "Prompt improvement" pill for the same reason.
 */
export function ActionCell({ event }: { event: AuditEventResponse }) {
  const primary = event.skill_name ?? event.skill_group ?? "—";
  return (
    <>
      <p className="text-sm text-[var(--color-text-primary)]">{primary}</p>
      {event.answer_check_message_id && <Pill variant="accent-outline">Answer check</Pill>}
      {event.prompt_improvement && <Pill variant="accent-outline">Prompt improvement</Pill>}
      {event.error_code && (
        <p className="font-mono text-xs" style={{ color: "var(--color-error)" }}>
          {event.error_code}
        </p>
      )}
      {event.mcp_tool && (
        <p className="font-mono text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {event.mcp_tool}
        </p>
      )}
    </>
  );
}
