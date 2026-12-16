import type { ServiceDaemonDefinition } from "@collhive/types";
import { limitsText, readyText } from "@/lib/serviceDaemons";

/** What a daemon declares: its command, ready check and limits (shared by the live and draft lists). */
export function ServiceDaemonDetails({ daemon }: { daemon: ServiceDaemonDefinition }) {
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
      <dt style={{ color: "var(--color-text-muted)" }}>Command</dt>
      <dd className="break-all font-mono" style={{ color: "var(--color-text-primary)" }}>
        {daemon.command.join(" ")}
      </dd>
      <dt style={{ color: "var(--color-text-muted)" }}>Ready when</dt>
      <dd style={{ color: "var(--color-text-secondary)" }}>{readyText(daemon.ready)}</dd>
      <dt style={{ color: "var(--color-text-muted)" }}>Limits</dt>
      <dd style={{ color: "var(--color-text-secondary)" }}>{limitsText(daemon)}</dd>
    </dl>
  );
}
