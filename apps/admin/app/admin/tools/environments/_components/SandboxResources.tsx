"use client";

import type { EnvironmentSessionLive } from "@collhive/types";
import { formatBytes } from "@/lib/runningSandboxes";
import { SandboxLiveNote } from "./SandboxLiveNote";
import { SandboxMeter } from "./SandboxMeter";
import { SandboxSection } from "./SandboxSection";

/**
 * Live CPU, memory and disk use against the sandbox's limits —
 * running sandboxes only. Disk is the /work workspace; memory includes the
 * files in /work and /tmp.
 */
export function SandboxResources({ live }: { live: EnvironmentSessionLive }) {
  const r = live.resources;
  return (
    <SandboxSection title="Resources" testId="sandbox-resources">
      <SandboxLiveNote live={live} />
      {r && (
        <div className="grid grid-cols-1 gap-6 md:grid-cols-3">
          <SandboxMeter
            label="CPU"
            used={r.cpu_percent}
            limit={100}
            text={`${r.cpu_percent.toFixed(1)}% of ${r.cpu_limit_cores} CPU`}
          />
          <SandboxMeter
            label="Memory"
            used={r.memory_used_bytes}
            limit={r.memory_limit_bytes}
            text={`${formatBytes(r.memory_used_bytes)} of ${formatBytes(r.memory_limit_bytes)}`}
            hint="Includes the files in the workspace and /tmp."
          />
          {r.disk_used_bytes != null && r.disk_limit_bytes != null ? (
            <SandboxMeter
              label="Disk"
              used={r.disk_used_bytes}
              limit={r.disk_limit_bytes}
              text={`${formatBytes(r.disk_used_bytes)} of ${formatBytes(r.disk_limit_bytes)}`}
              hint="The /work workspace only."
            />
          ) : (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Disk use could not be read.
            </p>
          )}
        </div>
      )}
    </SandboxSection>
  );
}
