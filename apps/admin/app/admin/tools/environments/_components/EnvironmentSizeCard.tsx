"use client";

import type { SandboxRunnerRef } from "@collhive/types";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { SandboxRefusalLink } from "@/app/admin/_components/SandboxRefusalLink";
import { Select } from "@/app/admin/_components/Select";
import type { EnvironmentDraft, EnvironmentErrors } from "@/lib/executionEnvironments";
import { GPU_KINDS, gpuOptionText } from "@/lib/sandboxGpus";
import { mibText } from "@/lib/sandboxSizes";

/**
 * The Size card of an environment: the CPUs, memory and `/work` space one
 * of its sandboxes gets. Each field is empty by default, which means the runner's default, shown
 * as the placeholder ("Runner default (2 GiB)") from the runner the environment resolves to.
 * Memory and work space are typed in GiB, in steps of 0.5. A value above the runner's maximum is
 * refused by the server and shown under the field with the numbers.
 *
 * The GPU select asks for none (the default), any or one vendor. An option the
 * environment's runner cannot serve is shown with its reason ("NVIDIA (Render box reports
 * none)", "Any (Render box is not dedicated)") and cannot be chosen; the server refuses it too.
 * With no runner known (the create form) every option is on offer and the server judges.
 */
export function EnvironmentSizeCard({
  draft,
  errors,
  runner,
  refusedRunnerId = null,
  onChange,
}: {
  draft: EnvironmentDraft;
  errors: EnvironmentErrors;
  /** Where the environment resolves to (its own choice, else the default), with its sizes. */
  runner: SandboxRunnerRef | null | undefined;
  /** The runner whose maximum refused the last save: a size error links to its settings. */
  refusedRunnerId?: string | null;
  onChange: (patch: Partial<EnvironmentDraft>) => void;
}) {
  const placeholder = (text: string | null) =>
    text === null ? "Runner default" : `Runner default (${text})`;
  return (
    <Card header={{ title: "Size" }}>
      <div className="flex flex-col gap-4" data-testid="environment-size">
        <div className="grid gap-4 md:grid-cols-3">
          <Input
            id="environment-cpus"
            label="CPUs"
            inputMode="numeric"
            value={draft.cpus}
            placeholder={placeholder(
              runner?.default_cpus == null ? null : String(runner.default_cpus)
            )}
            error={errors.cpus}
            onChange={(e) => onChange({ cpus: e.target.value })}
          />
          <Input
            id="environment-memory"
            label="Memory (GiB)"
            inputMode="decimal"
            value={draft.memoryGib}
            placeholder={placeholder(
              runner?.default_memory_mib == null ? null : mibText(runner.default_memory_mib)
            )}
            error={errors.memory_mib}
            onChange={(e) => onChange({ memoryGib: e.target.value })}
          />
          <Input
            id="environment-work"
            label="Work space (GiB)"
            inputMode="decimal"
            value={draft.workGib}
            placeholder={placeholder(
              runner?.default_work_mib == null ? null : mibText(runner.default_work_mib)
            )}
            error={errors.work_mib}
            onChange={(e) => onChange({ workGib: e.target.value })}
          />
        </div>
        {refusedRunnerId && (errors.cpus || errors.memory_mib || errors.work_mib) && (
          <p className="text-xs">
            <SandboxRefusalLink runnerId={refusedRunnerId} />
          </p>
        )}
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Work space (/work) and /tmp live in memory; at least 768 MiB is left for programs. Changes
          apply to the next session.
        </p>
        <div className="max-w-xs">
          <Select
            id="environment-gpu"
            label="GPU"
            value={draft.gpu}
            error={errors.gpu}
            helper="A GPU runs only on a runner dedicated to GPU sandboxes. One GPU per session; a session waits for none: it is refused when all are in use."
            onChange={(e) => onChange({ gpu: e.target.value as EnvironmentDraft["gpu"] })}
          >
            {GPU_KINDS.map((kind) => {
              const option = gpuOptionText(kind, runner);
              return (
                <option key={kind} value={kind} disabled={option.disabled && kind !== draft.gpu}>
                  {option.text}
                </option>
              );
            })}
          </Select>
        </div>
      </div>
    </Card>
  );
}
