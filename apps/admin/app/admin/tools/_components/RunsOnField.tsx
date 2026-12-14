"use client";

import type {
  EnvironmentGpu,
  SandboxRunnerRef,
  SandboxRunnerResponse,
  SandboxRunnersResponse,
} from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import { Select } from "@/app/admin/_components/Select";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { gpuReason } from "@/lib/sandboxGpus";
import { moveConfirmText } from "@/lib/sandboxRunners";
import { type SizeAsk, tooSmallReason } from "@/lib/sandboxSizes";

/**
 * "Runs on": which sandbox runner an environment or a service uses. A select
 * of the enabled runners with "Default (<name>)" first. Choosing another asks first, because the
 * move ends the record's live work; nothing is sent until the admin confirms. The choice is the
 * record's own: `null` means "follow the default", and only a deliberate, confirmed change
 * reaches `onChange` - a save of the rest of the record never carries it. A runner whose maximum
 * is below the size the record asks for (`ask`) stays in the list as
 * "(too small: max 4 CPUs)" and cannot be chosen; a record that asks for nothing fits any.
 */
export function RunsOnField({
  kind,
  recordName,
  runnerId,
  runner,
  keptProcesses,
  ask,
  gpu,
  onChange,
}: {
  kind: "environment" | "service";
  recordName: string;
  /** The record's own choice; null follows the default. */
  runnerId: string | null | undefined;
  /** Where that resolves to, with its last check. */
  runner: SandboxRunnerRef | null | undefined;
  /** True for a service that keeps one process per employee. */
  keptProcesses: boolean;
  /** The size the record asks for; runners too small for it cannot be chosen. */
  ask?: SizeAsk | null;
  /** The GPU the environment asks for: a runner that is not dedicated to GPU
   * sandboxes, or reports no matching GPU, stays in the list as "(not dedicated)" / "(no GPU)"
   * and cannot be chosen. */
  gpu?: EnvironmentGpu | null;
  onChange: (runnerId: string | null) => Promise<void>;
}) {
  const client = useClient();
  const [list, setList] = useState<SandboxRunnersResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    client.admin
      .listSandboxRunners()
      .then((out) => {
        if (live) setList(out);
      })
      .catch(() => {
        if (live) setLoadError("The runners could not be loaded.");
      });
    return () => {
      live = false;
    };
  }, [client]);

  const stored = runnerId ?? "";
  const runners = list?.runners ?? [];
  const defaultName =
    runners.find((r) => r.is_default)?.display_name ??
    list?.implicit_default?.display_name ??
    (runner?.is_default ? runner.display_name : "the default runner");
  const enabled = runners.filter((r) => r.enabled);
  // A record may sit on a runner that is disabled now: keep it visible, not choosable again.
  const current = runnerId ? runners.find((r) => r.id === runnerId) : undefined;
  const showCurrent = current && !current.enabled;

  const defaultRunner = runners.find((r) => r.is_default);
  // Why a runner cannot take the record: too small for its size, or without the GPU it asks for.
  const reasonOf = (r: SandboxRunnerResponse) => tooSmallReason(r, ask) ?? gpuReason(r, gpu);
  const defaultSmall = defaultRunner ? reasonOf(defaultRunner) : null;
  // Where the record sits now, and where the chosen option would put it. When they are the same
  // runner, nothing ends: only the record's own choice (pinned or following) changes.
  const currentId = runner?.id ?? runnerId ?? defaultRunner?.id ?? null;
  const targetId = pending === "" ? (defaultRunner?.id ?? null) : pending;
  const sameRunner = pending !== null && targetId !== null && targetId === currentId;

  const nameOf = (id: string) =>
    id === "" ? defaultName : (runners.find((r) => r.id === id)?.display_name ?? "that runner");

  async function confirm() {
    if (pending === null) return;
    setBusy(true);
    setError(null);
    try {
      await onChange(pending === "" ? null : pending);
      setPending(null);
    } catch (e) {
      setError(definitionErrorText(e, "The runner could not be changed."));
      setPending(null);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-2" data-testid="runs-on">
      <div className="flex items-end gap-3">
        <div className="min-w-0 flex-1">
          <Select
            id="runs-on"
            label="Runs on"
            value={pending ?? stored}
            disabled={busy || list === null}
            aria-describedby={
              runner?.check_ok === false && runner.check_error && !loadError
                ? "runs-on-error-detail"
                : undefined
            }
            helper={`Where this ${kind}'s sandboxes run and its image is built.`}
            onChange={(e) => {
              setError(null);
              const next = e.target.value === stored ? null : e.target.value;
              setPending(next);
              if (next === null) return;
              // The default may have changed since the page loaded: decide from a fresh read.
              setRefreshing(true);
              client.admin
                .listSandboxRunners()
                .then((out) => setList(out))
                .catch(() => {})
                .finally(() => setRefreshing(false));
            }}
          >
            <option value="" disabled={defaultSmall !== null && stored !== ""}>
              Default ({defaultName}){defaultSmall ? ` (${defaultSmall})` : ""}
            </option>
            {enabled.map((r) => {
              const small = reasonOf(r);
              return (
                <option key={r.id} value={r.id} disabled={small !== null && r.id !== stored}>
                  {r.display_name}
                  {small ? ` (${small})` : ""}
                </option>
              );
            })}
            {showCurrent && (
              <option value={current.id} disabled>
                {current.display_name} (disabled)
              </option>
            )}
          </Select>
        </div>
        {runner?.check_ok === false && (
          <span title={runner.check_error ?? undefined} className="pb-6">
            <Pill variant="warn">Runner unreachable</Pill>
          </span>
        )}
      </div>
      {runner?.check_ok === false && runner.check_error && (
        <p
          id="runs-on-error-detail"
          className="text-xs"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {runner.check_error}
        </p>
      )}
      {loadError && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      {pending !== null && (
        <fieldset
          className="m-0 flex min-w-0 flex-col gap-2 p-3 text-[13px]"
          data-testid="runs-on-confirm"
          style={{ border: "1px solid var(--color-border-dark)" }}
        >
          <legend className="sr-only">Confirm the move</legend>
          <span style={{ color: "var(--color-text-primary)" }}>
            {sameRunner
              ? pending === ""
                ? `From now on «${recordName}» follows the default runner (now ${defaultName}).`
                : `From now on «${recordName}» stays on ${nameOf(pending)} even if the default changes.`
              : moveConfirmText(recordName, nameOf(pending), keptProcesses)}
          </span>
          <div className="flex gap-2">
            <Btn size="sm" disabled={busy || refreshing} onClick={() => void confirm()}>
              {busy ? "Saving..." : sameRunner ? "Save" : "Move"}
            </Btn>
            <Btn variant="ghost" size="sm" disabled={busy} onClick={() => setPending(null)}>
              Cancel
            </Btn>
          </div>
        </fieldset>
      )}
    </div>
  );
}
