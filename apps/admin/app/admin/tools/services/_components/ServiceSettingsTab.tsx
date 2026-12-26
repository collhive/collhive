"use client";

import type { ServiceResponse } from "@collhive/types";
import { Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { SandboxRefusalLink } from "@/app/admin/_components/SandboxRefusalLink";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { useClient } from "@/lib/client";
import { refusalRunnerId } from "@/lib/sandboxRefusal";
import { cpusText, mibText } from "@/lib/sandboxSizes";
import {
  callMemoryMib,
  FORM_ERROR_KEY,
  isStdioMcp,
  maxCallsForMemory,
  SERVICE_CALL_MEMORY_FLOOR_MIB,
  SERVICE_CALL_NPROC_MAX,
  SERVICE_CALL_NPROC_MIN,
  SERVICE_CALL_TIMEOUT_MAX_SECONDS,
  SERVICE_CALL_TIMEOUT_MIN_SECONDS,
  SERVICE_IDLE_TIMEOUT_MAX_SECONDS,
  SERVICE_IDLE_TIMEOUT_MIN_SECONDS,
  SERVICE_MAX_CONCURRENT_CALLS_MAX,
  SERVICE_MAX_CONCURRENT_CALLS_MIN,
  SERVICE_MAX_LIFETIME_MAX_SECONDS,
  SERVICE_MAX_LIFETIME_MIN_SECONDS,
  SERVICE_MEMORY_MAX_MIB,
  SERVICE_MEMORY_MIN_MIB,
  type ServiceErrors,
  type ServiceSettingsDraft,
  serviceErrorText,
  serviceRefusalOf,
  serviceSettingsDraftOf,
  serviceSettingsPatchOf,
  validateServiceSettings,
} from "@/lib/services";
import { RunsOnField } from "../../_components/RunsOnField";
import { ServiceConcurrencyWarning } from "./ServiceConcurrencyWarning";
import { ServiceLifecycleCard } from "./ServiceLifecycleCard";
import { ServiceLiveViewCard } from "./ServiceLiveViewCard";
import { ServiceStorageCard } from "./ServiceStorageCard";
import { TabSaveRow } from "./TabSaveRow";

/**
 * The Settings tab: name, whether employees can call the service at all, the
 * call timeout, how many calls run at once, the warm container's idle
 * timeout and maximum lifetime, and the process lifecycle (a fresh process per
 * call, or one kept per employee), the persistent data folder's card and, for a service whose code
 * the admin wrote, the live view card. None of these is part of a version: a save
 * applies from the next call. Switching the service off stops employees'
 * calls; Try it still works. Delete opens a plain yes/no confirm.
 */
export function ServiceSettingsTab({
  service,
  onSaved,
  onDirtyChange,
  onDelete,
  onToolChanged,
}: {
  service: ServiceResponse;
  onSaved: (service: ServiceResponse) => void;
  /** A tool's live view switch was saved: the page re-reads the service. */
  onToolChanged?: () => void;
  onDirtyChange: (dirty: boolean) => void;
  onDelete: () => void;
}) {
  const client = useClient();
  const [draft, setDraft] = useState(() => serviceSettingsDraftOf(service));
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<ServiceErrors>({});
  // The runner whose maximum refused a size: the Limits card links to its settings.
  const [refusedRunner, setRefusedRunner] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);

  // What the typed memory and count buy, live (the server judges the save).
  const typedMemory = Number.parseInt(draft.memory, 10);
  const typedCalls = Number.parseInt(draft.maxConcurrent, 10);
  const memory = Number.isFinite(typedMemory) ? typedMemory : service.memory_mib;
  const calls = Number.isFinite(typedCalls) && typedCalls > 0 ? typedCalls : 1;
  const allowed =
    memory === undefined ? SERVICE_MAX_CONCURRENT_CALLS_MAX : maxCallsForMemory(memory);
  const dirty = Object.keys(serviceSettingsPatchOf(draft, service)).length > 0;
  const errors = { ...serverErrors, ...(attempted ? validateServiceSettings(draft) : {}) };

  const onDirtyRef = useRef(onDirtyChange);
  onDirtyRef.current = onDirtyChange;
  useEffect(() => {
    onDirtyRef.current(dirty);
  }, [dirty]);

  function update(patch: Partial<ServiceSettingsDraft>) {
    setDraft((d) => ({ ...d, ...patch }));
    setServerErrors({});
    setRefusedRunner(null);
    setSaved(false);
  }

  async function save() {
    setAttempted(true);
    setServerErrors({});
    setRefusedRunner(null);
    if (Object.keys(validateServiceSettings(draft)).length > 0) return;
    setSaving(true);
    try {
      const result = await client.admin.patchService(
        service.id,
        serviceSettingsPatchOf(draft, service)
      );
      onSaved(result);
      setDraft(serviceSettingsDraftOf(result));
      setAttempted(false);
      setSaved(true);
    } catch (e) {
      setRefusedRunner(refusalRunnerId(e));
      setServerErrors(
        serviceRefusalOf(e) ?? {
          [FORM_ERROR_KEY]: serviceErrorText(e, "Failed to save the settings"),
        }
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <Card header={{ title: "Service" }}>
        <div className="flex flex-col gap-4">
          <Input
            id="service-settings-name"
            label="Name"
            value={draft.displayName}
            error={errors.display_name}
            onChange={(e) => update({ displayName: e.target.value })}
          />
          <RunsOnField
            kind="service"
            recordName={service.display_name}
            runnerId={service.runner_id}
            runner={service.runner}
            keptProcesses={service.lifecycle === "per_user"}
            ask={{ cpus: service.cpus, memory_mib: service.memory_mib }}
            onChange={async (runnerId) => {
              // Saves on its own, after a confirm: an explicit null follows the default, and
              // the settings save below never carries `runner_id`.
              onSaved(await client.admin.patchService(service.id, { runner_id: runnerId }));
            }}
          />
          <div className="flex flex-col gap-1">
            <Toggle
              id="service-enabled"
              label="Enabled"
              checked={draft.enabled}
              onChange={(enabled) => update({ enabled })}
            />
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Switch off to stop employees&apos; calls; Try it still works.
            </p>
          </div>
        </div>
      </Card>
      <Card header={{ title: "Limits" }}>
        <div className="grid gap-4 md:grid-cols-2">
          <Input
            id="service-call-timeout"
            label="Call timeout (seconds)"
            inputMode="numeric"
            value={draft.callTimeout}
            helper={`${SERVICE_CALL_TIMEOUT_MIN_SECONDS} to ${SERVICE_CALL_TIMEOUT_MAX_SECONDS}. A call running longer is stopped.`}
            error={errors.call_timeout_seconds}
            onChange={(e) => update({ callTimeout: e.target.value })}
          />
          <Input
            id="service-max-concurrent"
            label="Maximum concurrent calls"
            inputMode="numeric"
            value={draft.maxConcurrent}
            helper={`${SERVICE_MAX_CONCURRENT_CALLS_MIN} to ${allowed} with this memory (each call needs at least ${SERVICE_CALL_MEMORY_FLOOR_MIB} MiB). Beyond the limit, calls wait or are refused as busy.`}
            error={errors.max_concurrent_calls}
            onChange={(e) => update({ maxConcurrent: e.target.value })}
          />
          <Input
            id="service-memory"
            label="Memory (MiB)"
            inputMode="numeric"
            value={draft.memory}
            helper={`${SERVICE_MEMORY_MIN_MIB} to ${SERVICE_MEMORY_MAX_MIB}${service.runner?.max_memory_mib == null ? "" : `, and at most ${mibText(service.runner.max_memory_mib)} on ${service.runner.display_name}`}. Each call may use about ${memory === undefined ? "?" : callMemoryMib(memory, calls)} MiB with ${calls} concurrent calls; up to ${allowed} concurrent calls fit.`}
            error={errors.memory_mib}
            onChange={(e) => update({ memory: e.target.value })}
          />
          <Input
            id="service-cpus"
            label="CPUs"
            inputMode="numeric"
            value={draft.cpus}
            placeholder={
              service.runner?.default_cpus == null
                ? "Runner default"
                : `Runner default (${service.runner.default_cpus})`
            }
            helper={`Changes replace the warm container on its next call.${service.runner?.max_cpus == null ? "" : ` ${service.runner.display_name} allows at most ${cpusText(service.runner.max_cpus)}.`}`}
            error={errors.cpus}
            onChange={(e) => update({ cpus: e.target.value })}
          />
          <ServiceConcurrencyWarning service={service} />
          <Input
            id="service-call-nproc"
            label="Threads per call"
            inputMode="numeric"
            value={draft.callNproc}
            helper={`${SERVICE_CALL_NPROC_MIN} to ${SERVICE_CALL_NPROC_MAX}. How many processes and threads one call may run. Raise it only for software that needs many, such as a headless browser (256). One call can then use more of this service's container, never another service's.`}
            error={errors.call_nproc}
            onChange={(e) => update({ callNproc: e.target.value })}
          />
          <Input
            id="service-idle-timeout"
            label="Idle timeout (seconds)"
            inputMode="numeric"
            value={draft.idleTimeout}
            helper={`${SERVICE_IDLE_TIMEOUT_MIN_SECONDS} to ${SERVICE_IDLE_TIMEOUT_MAX_SECONDS}. The warm container ends when unused this long.`}
            error={errors.idle_timeout_seconds}
            onChange={(e) => update({ idleTimeout: e.target.value })}
          />
          <Input
            id="service-max-lifetime"
            label="Maximum lifetime (seconds)"
            inputMode="numeric"
            value={draft.maxLifetime}
            helper={`${SERVICE_MAX_LIFETIME_MIN_SECONDS} to ${SERVICE_MAX_LIFETIME_MAX_SECONDS}. The warm container never lives longer.`}
            error={errors.max_lifetime_seconds}
            onChange={(e) => update({ maxLifetime: e.target.value })}
          />
        </div>
        {refusedRunner && (errors.cpus || errors.memory_mib) && (
          <p className="mt-3 text-xs">
            <SandboxRefusalLink runnerId={refusedRunner} />
          </p>
        )}
      </Card>
      <ServiceStorageCard
        service={service}
        draft={draft}
        errors={errors}
        onChange={update}
        onDeleted={onSaved}
      />
      <ServiceLifecycleCard service={service} draft={draft} errors={errors} onChange={update} />
      {!isStdioMcp(service) && (
        <ServiceLiveViewCard
          service={service}
          draft={draft}
          errors={errors}
          onChange={update}
          onToolChanged={() => onToolChanged?.()}
        />
      )}
      <TabSaveRow
        agentId="btn-save-service-settings"
        dirty={dirty}
        saving={saving}
        onSave={() => {
          save().catch(() => {});
        }}
        label="Save settings"
        error={errors[FORM_ERROR_KEY]}
        note={saved ? "Saved. It applies from the next call; no new version was created." : null}
      />
      <Card header={{ title: "Delete" }}>
        <div className="flex items-center justify-between gap-4">
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Deleting erases the service with its versions, secrets and images.
          </p>
          <Btn
            variant="danger"
            icon={<Trash2 size={13} />}
            data-agent-id="btn-delete-service"
            onClick={onDelete}
          >
            Delete
          </Btn>
        </div>
      </Card>
    </div>
  );
}
