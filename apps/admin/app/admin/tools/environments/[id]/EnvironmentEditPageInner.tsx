"use client";

import type { ExecutionEnvironmentResponse } from "@collhive/types";
import { Download, Loader2, Trash2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { DefinitionSettingsCard } from "@/app/admin/tools/_components/DefinitionSettingsCard";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { environmentDraftOf } from "@/lib/executionEnvironments";
import { DefinitionOrigin } from "../../_components/DefinitionOrigin";
import { DefinitionUpdateNote } from "../../_components/DefinitionUpdateNote";
import { ExportDefinitionPanel } from "../../_components/ExportDefinitionPanel";
import { HelperFilesCard } from "../../_components/HelperFilesCard";
import { RunsOnField } from "../../_components/RunsOnField";
import { useRetainedUpdate } from "../../_components/useRetainedUpdate";
import { DeleteEnvironmentModal } from "../_components/DeleteEnvironmentModal";
import { EnvironmentBlockedSitesCard } from "../_components/EnvironmentBlockedSitesCard";
import { EnvironmentForm } from "../_components/EnvironmentForm";
import { EnvironmentHelpers } from "../_components/EnvironmentHelpers";
import { EnvironmentImageStatusSlot } from "../_components/EnvironmentImageStatusSlot";

/**
 * `/admin/tools/environments/[id]` — edit one execution environment. Saving sends the whole definition (the server replaces `tools`
 * whole) and keeps the admin on the page with the saved values; the header
 * names every tool a persona attaching it
 * receives. "Delete" confirms in a `ConfirmModal`.
 */
export function EnvironmentEditPageInner({ environmentId }: { environmentId: string }) {
  const client = useClient();
  const router = useRouter();
  const [environment, setEnvironment] = useState<ExecutionEnvironmentResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [exporting, setExporting] = useState(false);
  // Bumped when the assistant navigates here, so the form (which keeps its own
  // draft) starts over from the reloaded environment.
  const [reloadTick, setReloadTick] = useState(0);
  // The Helpers list refetches on every assistant navigate, dirty form or not.
  const [helpersTick, setHelpersTick] = useState(0);
  // The form's draft holds unsaved edits: an assistant reload must keep them
  // and say so instead.
  const dirtyRef = useRef(false);
  const [staleNotice, setStaleNotice] = useState(false);

  const load = useCallback(async () => {
    try {
      setEnvironment(await client.admin.getExecutionEnvironment(environmentId));
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load the environment"));
    } finally {
      setLoading(false);
    }
  }, [client, environmentId]);

  useEffect(() => {
    load();
  }, [load]);

  // The assistant changed this environment while it is open: router.push to the
  // current route is a no-op, so reload and re-seed the form ourselves.
  useAgentNavigateReload(async () => {
    await load();
    setHelpersTick((t) => t + 1);
    if (dirtyRef.current) {
      setStaleNotice(true);
    } else {
      setStaleNotice(false);
      setReloadTick((t) => t + 1);
    }
  });

  const updateOffer = useRetainedUpdate(environment?.update_available);

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  if (!environment) {
    return (
      <div className="flex-1 p-8 text-sm" style={{ color: "var(--color-error)" }}>
        {loadError ?? "Environment not found."}
      </div>
    );
  }

  return (
    <>
      <EnvironmentForm
        key={`${environment.id}:${reloadTick}`}
        onDirtyChange={(dirty) => {
          dirtyRef.current = dirty;
        }}
        mode="edit"
        initial={environmentDraftOf(environment)}
        header={
          <>
            <PageHeader
              title="Edit environment"
              description={
                <span className="flex flex-col gap-1">
                  <span data-testid="environment-manifest-tools">
                    A persona attaching it gets:{" "}
                    <span className="font-mono" style={{ color: "var(--color-text-secondary)" }}>
                      {environment.manifest_tool_names.join(", ")}
                    </span>
                  </span>
                  {environment.imported_from && (
                    <DefinitionOrigin origin={environment.imported_from} />
                  )}
                  {staleNotice && (
                    <span
                      role="status"
                      data-testid="environment-stale-notice"
                      style={{ color: "var(--color-warning)" }}
                    >
                      The assistant changed this environment. Your unsaved edits are kept. Saving
                      will overwrite its change; reload to see it.
                    </span>
                  )}
                </span>
              }
              actions={
                <>
                  <Btn
                    variant="secondary"
                    icon={<Download size={13} />}
                    data-agent-id="btn-export-definition"
                    onClick={() => setExporting((open) => !open)}
                  >
                    Export definition
                  </Btn>
                  <Btn
                    variant="danger"
                    icon={<Trash2 size={13} />}
                    data-agent-id="btn-delete-environment"
                    onClick={() => setDeleting(true)}
                  >
                    Delete
                  </Btn>
                </>
              }
            />
            {updateOffer && environment && (
              <div className="mb-6">
                <DefinitionUpdateNote
                  kind="workspace"
                  serverId={environment.id}
                  update={updateOffer}
                  onChanged={() => {
                    load()
                      .then(() => setReloadTick((t) => t + 1))
                      .catch(() => {});
                  }}
                />
              </div>
            )}
            {exporting && (
              <div className="mb-6">
                <ExportDefinitionPanel
                  kind="workspace"
                  recordId={environment.id}
                  displayName={environment.display_name}
                  importedVersion={environment.imported_from?.definition_version}
                  onClose={() => setExporting(false)}
                />
              </div>
            )}
          </>
        }
        statusSlot={
          <>
            <EnvironmentImageStatusSlot environment={environment} />
            <DefinitionSettingsCard
              kind="environments"
              recordId={environment.id}
              onChanged={load}
            />
          </>
        }
        runner={environment.runner}
        runsOnSlot={
          <RunsOnField
            kind="environment"
            recordName={environment.display_name}
            runnerId={environment.runner_id}
            runner={environment.runner}
            keptProcesses={false}
            ask={{
              cpus: environment.cpus,
              memory_mib: environment.memory_mib,
              work_mib: environment.work_mib,
            }}
            gpu={environment.gpu}
            onChange={async (runnerId) => {
              // Only a confirmed move reaches here: an explicit null follows the default.
              setEnvironment(
                await client.admin.patchExecutionEnvironment(environment.id, {
                  runner_id: runnerId,
                })
              );
            }}
          />
        }
        helpersSlot={
          <>
            <EnvironmentBlockedSitesCard
              environment={environment}
              reloadSignal={helpersTick}
              onSaved={(saved) => {
                setEnvironment(saved);
                if (dirtyRef.current) {
                  setStaleNotice(true);
                } else {
                  setReloadTick((t) => t + 1);
                }
              }}
            />
            <HelperFilesCard
              kind="workspace"
              id={environment.id}
              reloadSignal={helpersTick}
              onChanged={() => {
                load().catch(() => {});
              }}
            />
            <EnvironmentHelpers environmentId={environment.id} reloadSignal={helpersTick} />
          </>
        }
        onCancel={() => router.push("/admin/tools/environments")}
        onSubmit={async (body) => {
          const saved = await client.admin.patchExecutionEnvironment(environment.id, body);
          setEnvironment(saved);
          setStaleNotice(false);
          return environmentDraftOf(saved);
        }}
      />
      {deleting && (
        <DeleteEnvironmentModal
          environment={environment}
          onClose={() => setDeleting(false)}
          onDeleted={() => router.push("/admin/tools/environments")}
        />
      )}
    </>
  );
}
