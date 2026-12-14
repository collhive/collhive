"use client";

import type { SandboxRunnerConflict, SandboxRunnerResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { runnerConflictOf } from "@/lib/sandboxRunners";
import { SandboxRunnerConflictNotice } from "./SandboxRunnerConflictNotice";

/**
 * Delete a runner, confirmed in place. A runner in use is refused by the server
 * with the records on it; when only sandboxes and builds still sit on it (`can_force`) the admin
 * may end them and delete anyway, after a second confirm that says what it does.
 */
export function SandboxRunnerDeleteConfirm({
  runner,
  onDeleted,
  onCancel,
}: {
  runner: SandboxRunnerResponse;
  onDeleted: () => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState<SandboxRunnerConflict | null>(null);
  const [forcing, setForcing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function remove(force: boolean) {
    setBusy(true);
    setError(null);
    try {
      await client.admin.deleteSandboxRunner(runner.id, force ? { force: true } : undefined);
      onDeleted();
    } catch (e) {
      const c = runnerConflictOf(e);
      if (c) {
        setConflict(c);
        setForcing(false);
      } else setError(definitionErrorText(e, "The runner could not be deleted."));
    } finally {
      setBusy(false);
    }
  }

  const ended = conflict?.unreleased ?? 0;
  return (
    <div
      className="flex flex-col gap-2 p-3 text-[13px]"
      data-testid="sandbox-runner-delete"
      style={{ borderBottom: "1px solid var(--color-border-dark)" }}
    >
      {forcing ? (
        <>
          <span style={{ color: "var(--color-text-primary)" }}>
            Delete «{runner.display_name}» anyway? CollHive marks the {ended}{" "}
            {ended === 1 ? "sandbox" : "sandboxes"} and builds recorded on it as ended, asks the
            runner to remove them if it still answers, then deletes it. Only do this if the runner
            is gone for good or you accept ending them.
          </span>
          <div className="flex gap-2">
            <Btn variant="danger" size="sm" disabled={busy} onClick={() => void remove(true)}>
              End them and delete
            </Btn>
            <Btn variant="ghost" size="sm" onClick={onCancel}>
              Cancel
            </Btn>
          </div>
        </>
      ) : (
        <>
          <span style={{ color: "var(--color-text-primary)" }}>Delete {runner.display_name}?</span>
          {conflict && <SandboxRunnerConflictNotice conflict={conflict} />}
          {error && (
            <p role="alert" style={{ color: "var(--color-error)" }}>
              {error}
            </p>
          )}
          <div className="flex gap-2">
            {!conflict && (
              <Btn variant="danger" size="sm" disabled={busy} onClick={() => void remove(false)}>
                Delete
              </Btn>
            )}
            {conflict?.can_force && (
              <Btn variant="danger" size="sm" disabled={busy} onClick={() => setForcing(true)}>
                Delete anyway
              </Btn>
            )}
            <Btn variant="ghost" size="sm" onClick={onCancel}>
              {conflict ? "Close" : "Cancel"}
            </Btn>
          </div>
        </>
      )}
    </div>
  );
}
