"use client";

import type { ServiceDaemonStatus } from "@collhive/types";
import { useId, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import {
  daemonStateLabel,
  daemonStateVariant,
  failedNotice,
  lastLines,
} from "@/lib/serviceDaemons";
import { ServiceDaemonDetails } from "./ServiceDaemonDetails";

/**
 * One daemon of the published version: its name, state badge, restart count and last exit code,
 * what it declares, a notice when CollHive gave up on it (and when that ends), and a collapsible
 * log tail (monospace, the end of its output, scrubbed by the server) with a Refresh button that
 * re-reads the section.
 */
export function ServiceDaemonRow({
  daemon,
  onRefresh,
  refreshing,
}: {
  daemon: ServiceDaemonStatus;
  onRefresh: () => void;
  refreshing: boolean;
}) {
  const [open, setOpen] = useState(false);
  const logId = useId();
  const name = daemon.definition.name;
  return (
    <li
      data-testid={`service-daemon-${name}`}
      className="flex flex-col gap-2 border p-3"
      style={{ borderColor: "var(--color-border)" }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span
          className="font-mono text-sm font-semibold"
          style={{ color: "var(--color-text-primary)" }}
        >
          {name}
        </span>
        <Pill variant={daemonStateVariant(daemon.state)}>{daemonStateLabel(daemon.state)}</Pill>
        {daemon.failed && <Pill variant="error">Failed</Pill>}
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {daemon.restart_count} restart{daemon.restart_count === 1 ? "" : "s"}
          {daemon.last_exit_code != null && ` · last exit code ${daemon.last_exit_code}`}
        </span>
      </div>
      <ServiceDaemonDetails daemon={daemon.definition} />
      {daemon.failed && (
        <p
          role="status"
          data-testid={`service-daemon-failed-${name}`}
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          {failedNotice(daemon.failed_until)}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Btn
          size="sm"
          variant="ghost"
          aria-expanded={open}
          aria-controls={logId}
          data-agent-id={`btn-daemon-log-${name}`}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? "Hide log" : "Show log"}
        </Btn>
        {open && (
          <Btn
            size="sm"
            variant="secondary"
            data-agent-id={`btn-daemon-log-refresh-${name}`}
            disabled={refreshing}
            onClick={onRefresh}
          >
            Refresh
          </Btn>
        )}
      </div>
      {open && (
        <pre
          id={logId}
          data-testid={`service-daemon-log-${name}`}
          className="max-h-64 overflow-auto whitespace-pre-wrap break-all border p-2 font-mono text-xs"
          style={{
            borderColor: "var(--color-border)",
            color: "var(--color-text-secondary)",
          }}
        >
          {daemon.log_tail ? lastLines(daemon.log_tail) : "No output yet."}
        </pre>
      )}
      {open && (
        <p
          data-testid={`service-daemon-log-note-${name}`}
          className="mt-1 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          Every admin sees this log. Only the service's secrets are hidden from it, not employees'
          data.
        </p>
      )}
    </li>
  );
}
