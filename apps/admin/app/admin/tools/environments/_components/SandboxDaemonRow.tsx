"use client";

import type { EnvironmentSessionDaemon } from "@collhive/types";
import { useId, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import { sandboxDaemonStateLabel, sandboxDaemonStateVariant } from "@/lib/sandboxDaemons";
import { lastLines } from "@/lib/serviceDaemons";

/**
 * One background process of a running sandbox: its name, state, generation (how often it was
 * started in this sandbox), restart count and last exit code, and a collapsible log tail (the end
 * of its output, control characters removed by the server).
 */
export function SandboxDaemonRow({ daemon }: { daemon: EnvironmentSessionDaemon }) {
  const [open, setOpen] = useState(false);
  const logId = useId();
  return (
    <li
      data-testid={`sandbox-daemon-${daemon.name}`}
      className="flex flex-col gap-2 border p-3"
      style={{ borderColor: "var(--color-border)" }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span
          className="font-mono text-sm font-semibold"
          style={{ color: "var(--color-text-primary)" }}
        >
          {daemon.name}
        </span>
        <Pill variant={sandboxDaemonStateVariant(daemon.state)}>
          {sandboxDaemonStateLabel(daemon.state)}
        </Pill>
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {daemon.generation != null && `start ${daemon.generation} · `}
          {daemon.restart_count} restart{daemon.restart_count === 1 ? "" : "s"}
          {daemon.last_exit_code != null && ` · last exit code ${daemon.last_exit_code}`}
        </span>
      </div>
      <div>
        <Btn
          size="sm"
          variant="ghost"
          aria-expanded={open}
          aria-controls={logId}
          data-agent-id={`btn-sandbox-daemon-log-${daemon.name}`}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? "Hide log" : "Show log"}
        </Btn>
      </div>
      {open && (
        <pre
          id={logId}
          data-testid={`sandbox-daemon-log-${daemon.name}`}
          className="max-h-64 overflow-auto whitespace-pre-wrap break-all border p-2 font-mono text-xs"
          style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}
        >
          {daemon.log_tail ? lastLines(daemon.log_tail) : "No output yet."}
        </pre>
      )}
    </li>
  );
}
