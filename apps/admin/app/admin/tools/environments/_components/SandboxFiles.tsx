"use client";

import type { EnvironmentSessionDetail } from "@collhive/types";
import { SandboxFilesIn } from "./SandboxFilesIn";
import { SandboxFilesOut } from "./SandboxFilesOut";
import { SandboxSection } from "./SandboxSection";

const heading = { color: "var(--color-text-secondary)" } as const;

/** Files in and out of the sandbox: names and sizes only, never contents, no download. */
export function SandboxFiles({ detail }: { detail: EnvironmentSessionDetail }) {
  return (
    <SandboxSection
      title="Files in and out"
      testId="sandbox-files"
      note="Names and sizes only; the files themselves are not available here."
    >
      <div className="flex flex-col gap-4">
        <div>
          <h3 className="mb-2 text-xs font-semibold" style={heading}>
            In
          </h3>
          <SandboxFilesIn files={detail.files_in} truncated={detail.files_in_truncated} />
        </div>
        <div>
          <h3 className="mb-2 text-xs font-semibold" style={heading}>
            Out
          </h3>
          <SandboxFilesOut files={detail.files_out} truncated={detail.files_out_truncated} />
        </div>
      </div>
    </SandboxSection>
  );
}
