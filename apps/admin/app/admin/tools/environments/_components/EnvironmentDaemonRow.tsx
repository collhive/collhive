"use client";

import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import type { DaemonDraft } from "@/lib/environmentDaemons";
import type { EnvironmentErrors } from "@/lib/executionEnvironments";

/**
 * One declared daemon: its name, command (one argument per line, no shell), when it counts as
 * ready (nothing, a port on localhost, or a command that must exit 0, with how long calls wait),
 * whether it is restarted, its memory and process limits (counted inside the sandbox's own) and
 * its environment. Each field shows its own error (a client check, or the server's
 * `daemons[j].…` refusal) under it.
 */
export function EnvironmentDaemonRow({
  daemon,
  index,
  errors,
  disabled,
  onChange,
}: {
  daemon: DaemonDraft;
  index: number;
  errors: EnvironmentErrors;
  disabled?: boolean;
  onChange: (patch: Partial<DaemonDraft>) => void;
}) {
  const at = `daemons[${index}]`;
  const n = index + 1;
  const id = `environment-daemon-${index}`;
  return (
    <fieldset className="flex min-w-0 flex-col gap-2 border-0 p-0" data-agent-id={id}>
      <legend className="sr-only">Daemon {n}</legend>
      <Input
        id={`${id}-name`}
        label={`Daemon ${n} name`}
        value={daemon.name}
        className="font-mono"
        spellCheck={false}
        autoComplete="off"
        helper="Lower case, letters, digits and hyphens. Shown in the sandbox's page and in errors."
        error={errors[`${at}.name`]}
        disabled={disabled}
        onChange={(e) => onChange({ name: e.target.value })}
      />
      <Textarea
        id={`${id}-command`}
        label={`Daemon ${n} command`}
        value={daemon.command}
        rows={3}
        className="font-mono"
        spellCheck={false}
        helper="One argument per line, the program first. No shell: write sh, -c and the line to run one."
        error={errors[`${at}.command`]}
        disabled={disabled}
        onChange={(e) => onChange({ command: e.target.value })}
      />
      <Select
        id={`${id}-ready-kind`}
        label={`Daemon ${n} is ready when`}
        value={daemon.readyKind}
        disabled={disabled}
        onChange={(e) => onChange({ readyKind: e.target.value as DaemonDraft["readyKind"] })}
      >
        <option value="none">it has started</option>
        <option value="port">a port on localhost accepts a connection</option>
        <option value="command">a command exits 0</option>
      </Select>
      {daemon.readyKind === "port" && (
        <Input
          id={`${id}-ready-port`}
          label={`Daemon ${n} ready port`}
          inputMode="numeric"
          value={daemon.readyPort}
          error={errors[`${at}.ready`]}
          disabled={disabled}
          onChange={(e) => onChange({ readyPort: e.target.value })}
        />
      )}
      {daemon.readyKind === "command" && (
        <Textarea
          id={`${id}-ready-command`}
          label={`Daemon ${n} ready command`}
          value={daemon.readyCommand}
          rows={2}
          className="font-mono"
          spellCheck={false}
          helper="One argument per line."
          error={errors[`${at}.ready`]}
          disabled={disabled}
          onChange={(e) => onChange({ readyCommand: e.target.value })}
        />
      )}
      {daemon.readyKind !== "none" && (
        <Input
          id={`${id}-ready-timeout`}
          label={`Daemon ${n} wait for ready (seconds)`}
          inputMode="numeric"
          value={daemon.readyTimeout}
          helper="How long the first call waits; then it fails naming the daemon and its log."
          disabled={disabled}
          onChange={(e) => onChange({ readyTimeout: e.target.value })}
        />
      )}
      <Select
        id={`${id}-restart`}
        label={`Daemon ${n} restart`}
        value={daemon.restart}
        disabled={disabled}
        onChange={(e) => onChange({ restart: e.target.value as DaemonDraft["restart"] })}
      >
        <option value="on_failure">when it exits (up to 5 failures in a row)</option>
        <option value="never">never</option>
      </Select>
      <Input
        id={`${id}-memory`}
        label={`Daemon ${n} memory (MiB)`}
        inputMode="numeric"
        value={daemon.memory}
        helper="Counted inside the sandbox's own memory."
        error={errors[`${at}.memory_mib`]}
        disabled={disabled}
        onChange={(e) => onChange({ memory: e.target.value })}
      />
      <Input
        id={`${id}-processes`}
        label={`Daemon ${n} processes`}
        inputMode="numeric"
        value={daemon.processes}
        helper="Counted inside the sandbox's own process limit."
        error={errors[`${at}.max_processes`]}
        disabled={disabled}
        onChange={(e) => onChange({ processes: e.target.value })}
      />
      <Textarea
        id={`${id}-env`}
        label={`Daemon ${n} environment`}
        value={daemon.env}
        rows={2}
        className="font-mono"
        spellCheck={false}
        helper="NAME=value, one per line. Plain values, never a secret."
        error={errors[`${at}.env`]}
        disabled={disabled}
        onChange={(e) => onChange({ env: e.target.value })}
      />
    </fieldset>
  );
}
