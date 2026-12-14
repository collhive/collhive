"use client";

import type { SandboxRunnerConflict, SandboxRunnerResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Input } from "@/app/admin/_components/Input";
import { Textarea } from "@/app/admin/_components/Textarea";
import { useClient } from "@/lib/client";
import { type RunnerFormErrors, runnerConflictOf, runnerFormErrors } from "@/lib/sandboxRunners";
import {
  type RunnerSizeDraft,
  runnerSizeDraftOf,
  runnerSizeErrors,
  runnerSizePatchOf,
  type SizeField,
} from "@/lib/sandboxSizes";
import { SandboxRunnerConflictNotice } from "./SandboxRunnerConflictNotice";
import { SandboxRunnerDedicatedConfirm } from "./SandboxRunnerDedicatedConfirm";
import { SandboxRunnerGpuFields } from "./SandboxRunnerGpuFields";
import { SandboxRunnerSizeFields } from "./SandboxRunnerSizeFields";

const SIZE_KEYS: SizeField[] = [
  "default_cpus",
  "default_memory_mib",
  "default_work_mib",
  "max_cpus",
  "max_memory_mib",
  "max_work_mib",
];

/**
 * Add or edit a sandbox runner: name, address, access token and the private
 * certificate authority. An inline panel, not a dialog (it holds typed input). The token is
 * write-only: a set one shows as "Token set" with Replace and Clear, never its value. Save writes
 * only what changed, then checks the runner and shows the answer; it saves even when the runner
 * is unreachable. The Sandbox size group holds the runner's default and
 * maximum CPUs, memory and work space; a size is sent only when the admin changed it, and a
 * lowering that would leave records too small is refused in place, listing them as links.
 */
export function SandboxRunnerPanel({
  runner,
  onClose,
  onSaved,
}: {
  runner: SandboxRunnerResponse | null;
  onClose: () => void;
  onSaved: (saved: SandboxRunnerResponse) => void;
}) {
  const client = useClient();
  // The runner this panel acts on: the one being edited, or the one this panel just created (a
  // second Save then edits it rather than creating another).
  const [current, setCurrent] = useState(runner);
  const [name, setName] = useState(runner?.display_name ?? "");
  const [url, setUrl] = useState(runner?.base_url ?? "");
  const [ca, setCa] = useState(runner?.tls_ca ?? "");
  const [token, setToken] = useState("");
  // The sizes as stored when the panel opened or last saved: only a change is sent.
  const [baseSizes, setBaseSizes] = useState<RunnerSizeDraft>(() => runnerSizeDraftOf(runner));
  const [sizes, setSizes] = useState<RunnerSizeDraft>(() => runnerSizeDraftOf(runner));
  // Whether the host is kept for GPU sandboxes (checking it asks for confirmation).
  const [dedicated, setDedicated] = useState(runner?.dedicated ?? false);
  const [confirmingDedicated, setConfirmingDedicated] = useState(false);
  const [conflict, setConflict] = useState<SandboxRunnerConflict | null>(null);
  const [errors, setErrors] = useState<RunnerFormErrors>({});
  const [saving, setSaving] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const dirty =
    name !== (current?.display_name ?? "") ||
    url !== (current?.base_url ?? "") ||
    ca !== (current?.tls_ca ?? "") ||
    SIZE_KEYS.some((k) => sizes[k] !== baseSizes[k]) ||
    dedicated !== (current?.dedicated ?? false) ||
    !!token;

  /** Dedicating the runner (newly checked) asks first, in place; everything else saves at once. */
  function requestSave() {
    if (dedicated && !(current?.dedicated ?? false) && !confirmingDedicated) {
      setConfirmingDedicated(true);
      return;
    }
    void save();
  }

  async function save() {
    setConfirmingDedicated(false);
    const unreadable = runnerSizeErrors(sizes, baseSizes);
    if (Object.keys(unreadable).length > 0) {
      setErrors({ sizes: unreadable });
      return;
    }
    setSaving(true);
    setErrors({});
    setConflict(null);
    setResult(null);
    const sizePatch = runnerSizePatchOf(sizes, baseSizes);
    let row: SandboxRunnerResponse;
    try {
      if (current) {
        const patch: {
          display_name?: string;
          base_url?: string;
          tls_ca?: string | null;
          dedicated?: boolean;
        } & typeof sizePatch = { ...sizePatch };
        if (name !== current.display_name) patch.display_name = name;
        if (url !== current.base_url) patch.base_url = url;
        if (ca !== (current.tls_ca ?? "")) patch.tls_ca = ca.trim() ? ca : null;
        if (dedicated !== (current.dedicated ?? false)) patch.dedicated = dedicated;
        row = Object.keys(patch).length
          ? await client.admin.updateSandboxRunner(current.id, patch)
          : current;
      } else {
        row = await client.admin.createSandboxRunner({
          display_name: name,
          base_url: url,
          ...(ca.trim() ? { tls_ca: ca } : {}),
          ...(dedicated ? { dedicated: true } : {}),
          ...sizePatch,
        });
      }
    } catch (e) {
      const refused = runnerConflictOf(e);
      if (
        refused?.code === "runner_too_small_for_records" ||
        refused?.code === "runner_needed_for_gpu"
      ) {
        setConflict(refused);
      } else setErrors(runnerFormErrors(e, "The runner could not be saved."));
      setSaving(false);
      return;
    }
    // What the server now holds is the new baseline (the server may have raised a maximum).
    const stored = runnerSizeDraftOf(row);
    setBaseSizes(stored);
    setSizes(stored);
    setCurrent(row);
    onSaved(row);
    try {
      if (token.trim()) {
        row = await client.admin.setSandboxRunnerToken(row.id, token.trim());
        setToken("");
        setCurrent(row);
        onSaved(row);
      }
    } catch (e) {
      // The runner exists now; only the token failed.
      setErrors(runnerFormErrors(e, "The token could not be saved."));
      setSaving(false);
      return;
    }
    try {
      row = await client.admin.checkSandboxRunner(row.id);
      setCurrent(row);
      onSaved(row);
      setResult(
        row.check_ok
          ? "Saved. The runner answered its check."
          : `Saved. The runner did not pass its check: ${row.check_error ?? "no answer"}`
      );
    } catch {
      setResult("Saved. The check could not be run; use Check now.");
    }
    setSaved(true);
    setSaving(false);
  }

  async function clearToken() {
    if (!current) return;
    setSaving(true);
    try {
      const updated = await client.admin.clearSandboxRunnerToken(current.id);
      setCurrent(updated);
      onSaved(updated);
    } catch (e) {
      setErrors(runnerFormErrors(e, "The token could not be cleared."));
    } finally {
      setSaving(false);
    }
  }

  const hasToken = current?.has_token ?? false;
  return (
    <InlinePanel
      title={runner ? `Edit ${runner.display_name}` : "Add a sandbox runner"}
      onClose={onClose}
      dirty={dirty}
    >
      <div className="flex max-w-xl flex-col gap-4" data-testid="sandbox-runner-panel">
        <Input
          label="Display name"
          id="sandbox-runner-name"
          value={name}
          error={errors.name}
          onChange={(e) => setName(e.target.value)}
        />
        <Input
          label="Address"
          id="sandbox-runner-url"
          value={url}
          error={errors.url}
          placeholder="https://host:8100"
          helper="https://… The runner's address; plain http only for a runner on this host."
          onChange={(e) => setUrl(e.target.value)}
        />
        <div className="flex flex-col gap-2">
          {hasToken && (
            <div className="flex items-center gap-3 text-[13px]">
              <span style={{ color: "var(--color-text-primary)" }}>Token set</span>
              <Btn variant="ghost" size="sm" disabled={saving} onClick={() => void clearToken()}>
                Clear token
              </Btn>
            </div>
          )}
          <Input
            label={hasToken ? "Replace token" : "Access token"}
            id="sandbox-runner-token"
            type="password"
            autoComplete="new-password"
            value={token}
            error={errors.token}
            helper="The token the runner expects. Sent to this address only; never shown again. Changing the address to another host removes it."
            onChange={(e) => setToken(e.target.value)}
          />
        </div>
        <SandboxRunnerSizeFields
          isNew={!current}
          draft={sizes}
          errors={errors.sizes ?? {}}
          host={current ?? {}}
          onChange={(field, value) => {
            setSizes((d) => ({ ...d, [field]: value }));
            setErrors((e) => ({ ...e, sizes: undefined }));
            setConflict(null);
          }}
        />
        <SandboxRunnerGpuFields
          dedicated={dedicated}
          runner={current}
          onChange={(value) => {
            setDedicated(value);
            setConfirmingDedicated(false);
            setConflict(null);
          }}
        />
        <Textarea
          label="TLS certificate authority"
          id="sandbox-runner-ca"
          value={ca}
          error={errors.ca}
          rows={4}
          spellCheck={false}
          className="font-mono"
          helper="Only if the runner's certificate is signed by a private CA. Paste the PEM."
          onChange={(e) => setCa(e.target.value)}
        />
        {conflict && <SandboxRunnerConflictNotice conflict={conflict} />}
        {confirmingDedicated && (
          <SandboxRunnerDedicatedConfirm
            busy={saving}
            onConfirm={() => void save()}
            onCancel={() => setConfirmingDedicated(false)}
          />
        )}
        {errors.general && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {errors.general}
          </p>
        )}
        {result && (
          <p
            role="status"
            data-testid="runner-check-result"
            className="text-sm"
            style={{ color: "var(--color-text-secondary)" }}
          >
            {result}
          </p>
        )}
        <div className="flex gap-2">
          <Btn
            data-agent-id="btn-save-sandbox-runner"
            disabled={
              saving || confirmingDedicated || !name.trim() || !url.trim() || (!dirty && saved)
            }
            onClick={requestSave}
          >
            {saving ? "Saving..." : "Save"}
          </Btn>
          <Btn variant="ghost" onClick={onClose}>
            {saved && !dirty ? "Done" : "Cancel"}
          </Btn>
        </div>
      </div>
    </InlinePanel>
  );
}
