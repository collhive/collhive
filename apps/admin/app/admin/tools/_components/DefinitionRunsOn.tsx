"use client";

import type {
  EnvironmentGpu,
  SandboxRunnerResponse,
  SandboxRunnersResponse,
} from "@collhive/types";
import { useEffect, useState } from "react";
import { Select } from "@/app/admin/_components/Select";
import { useClient } from "@/lib/client";
import { gpuReason } from "@/lib/sandboxGpus";
import { type SizeAsk, tooSmallReason } from "@/lib/sandboxSizes";

/**
 * "Runs on" for an import or a catalogue use, shown when the definition
 * carries a size or asks for a GPU: the runner the record is created on, the
 * default first. A runner whose maximum is below what the definition asks for stays visible as
 * "(too small)", and one that is not dedicated to GPU sandboxes or reports no matching GPU as
 * "(not dedicated)" / "(no GPU)"; none of them can be chosen, so the admin sees why. An empty
 * value means the default runner and nothing is sent.
 */
export function DefinitionRunsOn({
  id,
  ask,
  gpu,
  value,
  onChange,
}: {
  id: string;
  ask: SizeAsk | null;
  /** The GPU the definition asks for (null: none). */
  gpu?: EnvironmentGpu | null;
  /** "" is the default runner. */
  value: string;
  onChange: (runnerId: string) => void;
}) {
  const client = useClient();
  const [list, setList] = useState<SandboxRunnersResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    client.admin
      .listSandboxRunners()
      .then((out) => {
        if (live) setList(out);
      })
      .catch(() => {
        if (live) setError("The runners could not be loaded.");
      });
    return () => {
      live = false;
    };
  }, [client]);

  const runners = (list?.runners ?? []).filter((r) => r.enabled);
  const defaultRunner = runners.find((r) => r.is_default);
  const defaultName = defaultRunner?.display_name ?? list?.implicit_default?.display_name;
  const reasonOf = (r: SandboxRunnerResponse) => tooSmallReason(r, ask) ?? gpuReason(r, gpu);
  const defaultSmall = defaultRunner ? reasonOf(defaultRunner) : null;
  return (
    <div className="flex flex-col gap-1" data-testid="definition-runs-on">
      <Select
        id={id}
        label="Runs on"
        value={value}
        disabled={list === null}
        helper="Where this record's sandboxes run. The default runner is used unless you choose another."
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="" disabled={defaultSmall !== null}>
          Default{defaultName ? ` (${defaultName})` : ""}
          {defaultSmall ? ` (${defaultSmall})` : ""}
        </option>
        {runners
          .filter((r) => !r.is_default)
          .map((r) => {
            const small = reasonOf(r);
            return (
              <option key={r.id} value={r.id} disabled={small !== null}>
                {r.display_name}
                {small ? ` (${small})` : ""}
              </option>
            );
          })}
      </Select>
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
