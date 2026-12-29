"use client";

import type { EnvironmentSessionDetail } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { RESTART_DAEMONS_LABEL, sandboxCaption } from "@/lib/runningSandboxes";
import { RestartSandboxDaemonsModal } from "./RestartSandboxDaemonsModal";
import { SandboxDaemonRow } from "./SandboxDaemonRow";
import { SandboxSection } from "./SandboxSection";

/**
 * A running sandbox's background processes (daemons) on its View page: each with its state,
 * start count, restarts, last exit code and log tail, and **Restart background processes** (a
 * plain yes/no confirm). Read with the rest of the page, so it refreshes with it. Shows nothing
 * for a sandbox without daemons.
 */
export function SandboxDaemons({
  detail,
  onRestarted,
}: {
  detail: EnvironmentSessionDetail;
  onRestarted: () => void;
}) {
  const [restarting, setRestarting] = useState(false);
  const daemons = detail.live?.daemons;
  if (!daemons || daemons.length === 0) return null;
  return (
    <SandboxSection
      title="Background processes"
      testId="sandbox-daemons"
      note="Processes this sandbox keeps running beside its commands. A force-stop of a running command restarts them; a command that times out leaves them alone. Every admin sees these logs."
    >
      <ul className="flex flex-col gap-2">
        {daemons.map((d) => (
          <SandboxDaemonRow key={d.name} daemon={d} />
        ))}
      </ul>
      <div className="mt-3">
        <Btn
          size="sm"
          variant="secondary"
          data-agent-id="btn-restart-sandbox-daemons"
          onClick={() => setRestarting(true)}
        >
          {RESTART_DAEMONS_LABEL}
        </Btn>
      </div>
      {restarting && (
        <RestartSandboxDaemonsModal
          sessionId={detail.id}
          caption={sandboxCaption({
            environment: detail.environment,
            user: detail.user,
            started_at: detail.started_at,
          })}
          onClose={() => setRestarting(false)}
          onRestarted={() => {
            setRestarting(false);
            onRestarted();
          }}
        />
      )}
    </SandboxSection>
  );
}
