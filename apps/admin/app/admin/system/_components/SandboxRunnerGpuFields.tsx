"use client";

import type { SandboxRunnerResponse } from "@collhive/types";
import { TriangleAlert } from "lucide-react";
import { CheckboxField } from "@/app/admin/tools/environments/_components/CheckboxField";
import { DEDICATED_WARNING, gpuLine } from "@/lib/sandboxGpus";

/**
 * The "GPU sandboxes" group of the runner panel: the Dedicated checkbox - a GPU
 * runs only on a runner kept for GPU sandboxes, so it is off by default and checking it shows
 * the warning - and, once the runner has been checked, the GPUs it reports with who holds each.
 * A runner that reports GPUs without the flag says it never gets a GPU sandbox.
 */
export function SandboxRunnerGpuFields({
  dedicated,
  runner,
  onChange,
}: {
  dedicated: boolean;
  /** The saved runner, once there is one (its last check carries the GPUs). */
  runner: SandboxRunnerResponse | null;
  onChange: (dedicated: boolean) => void;
}) {
  const gpus = runner?.gpus ?? [];
  const checked = Boolean(runner?.checked_at);
  return (
    <fieldset
      className="m-0 flex min-w-0 flex-col gap-2 p-0"
      data-testid="sandbox-runner-gpu"
      style={{ border: "none" }}
    >
      <legend
        className="p-0 text-[11px] font-semibold"
        style={{ color: "var(--color-text-secondary)" }}
      >
        GPU sandboxes
      </legend>
      <CheckboxField
        id="sandbox-runner-dedicated"
        label="Dedicated to GPU sandboxes"
        checked={dedicated}
        onChange={onChange}
      />
      {dedicated && (
        <p
          data-testid="sandbox-runner-dedicated-warning"
          className="flex items-start gap-1.5 border px-3 py-2 text-xs"
          style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
        >
          <TriangleAlert
            size={13}
            className="mt-px shrink-0"
            style={{ color: "var(--color-warning)" }}
          />
          <span>{DEDICATED_WARNING}</span>
        </p>
      )}
      {checked && gpus.length > 0 && (
        <ul
          className="m-0 flex list-none flex-col gap-0.5 p-0 text-[13px]"
          data-testid="runner-gpus"
        >
          {gpus.map((g) => (
            <li key={g.id} style={{ color: "var(--color-text-primary)" }}>
              {gpuLine(g)}
            </li>
          ))}
        </ul>
      )}
      {checked && gpus.length > 0 && !runner?.dedicated && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          This runner offers GPUs, but runs GPU sandboxes only when it is dedicated to them.
        </p>
      )}
    </fieldset>
  );
}
