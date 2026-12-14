import type { AuditEventResponse } from "@collhive/types";

/**
 * The Audit Log's "Action" cell: the skill when the turn used one,
 * else the persona it ran as (`skill_group`), else "—". A failed turn adds its
 * error code as a red second line (every failed row, not only one that failed
 * before the Supervisor returned), then the tool's name.
 */
export function ActionCell({ event }: { event: AuditEventResponse }) {
  const primary = event.skill_name ?? event.skill_group ?? "—";
  return (
    <>
      <p className="text-sm text-[var(--color-text-primary)]">{primary}</p>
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
