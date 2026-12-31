"use client";

import type { SandboxRunnerRef } from "@collhive/types";
import { useEffect, useMemo, useRef, useState } from "react";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { apiErrorText } from "@/lib/apiErrorText";
import {
  carryDraftKeys,
  ENVIRONMENT_VALIDATION_TEXT,
  type EnvironmentDraft,
  type EnvironmentErrors,
  environmentBodyOf,
  environmentRefusalOf,
  isUnreadable422,
  NODE_PREREQUISITES,
  PYTHON_PREREQUISITES,
  validateEnvironmentDraft,
} from "@/lib/executionEnvironments";
import { refusalRunnerId } from "@/lib/sandboxRefusal";
import { EnvironmentDaemonsCard } from "./EnvironmentDaemonsCard";
import { EnvironmentFilesCard } from "./EnvironmentFilesCard";
import { EnvironmentSettingsFields } from "./EnvironmentSettingsFields";
import { EnvironmentSizeCard } from "./EnvironmentSizeCard";
import { LanguagePackagesCard } from "./LanguagePackagesCard";
import { PackagesEditor } from "./PackagesEditor";
import { ToolsEditor } from "./ToolsEditor";

export type EnvironmentBody = ReturnType<typeof environmentBodyOf>;

/**
 * The create / edit form of an execution environment.
 *
 * - **Sections:** the environment (display name, base image, enabled),
 *   packages, Python and Node.js (pip / npm lists), Files (pinned build-time downloads), sessions (timeouts, instances, the exec tool, internet
 *   access, the helper library's two limits), then the tools editor, then (edit
 *   only) the Helpers section (`helpersSlot`). `statusSlot` (edit only) renders right
 *   under the first section.
 * - **Client validation** mirrors the server (`lib/executionEnvironments.
 *   ts`). Nothing is checked before the first save; from then on every
 *   problem shows under its input as the admin types, and a failed save
 *   moves focus to the first invalid input.
 * - **A server refusal** (422 `ExecutionEnvironmentRefusal`) shows under
 *   the input its `field` path names; an unrecognised or list-shaped 422
 *   shows one generic line; anything else (a 409, a network error) shows
 *   the server's own sentence. Any edit clears the server's error.
 * - **The whole definition is sent** on every save, create and edit alike:
 *   the server replaces `tools` whole, so there is no partial PATCH.
 *   `onSubmit` resolves with the saved definition's draft (edit: the form
 *   resets to it) or nothing (create: the page navigates away).
 */
export function EnvironmentForm({
  mode,
  initial,
  onSubmit,
  onCancel,
  header,
  statusSlot,
  runsOnSlot,
  runner,
  helpersSlot,
  onDirtyChange,
}: {
  mode: "create" | "edit";
  initial: EnvironmentDraft;
  onSubmit: (body: EnvironmentBody) => Promise<EnvironmentDraft | undefined>;
  onCancel: () => void;
  /** The page's own `PageHeader`, scrolled with the form. */
  header: React.ReactNode;
  statusSlot?: React.ReactNode;
  /** Edit only: the "Runs on" choice, in the Environment card. It saves on its own
   * (a confirmed move), never with this form, so the form's body carries no `runner_id`. */
  runsOnSlot?: React.ReactNode;
  /** Edit only: where the environment resolves to, for the Size card's placeholders. A size is sent only when the admin changed it, never with an ordinary save. */
  runner?: SandboxRunnerRef | null;
  /** Edit only: the Helpers section, after the tools editor. */
  helpersSlot?: React.ReactNode;
  /** Reports whether the draft holds unsaved edits (the page decides on an assistant reload). */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const [draft, setDraft] = useState(initial);
  // The draft as stored: the sizes are sent only where the admin changed them.
  const storedRef = useRef(mode === "edit" ? initial : undefined);
  const [dirty, setDirty] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<EnvironmentErrors>({});
  // The runner whose maximum refused a size: the Size card links to its settings.
  const [refusedRunner, setRefusedRunner] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [focusTick, setFocusTick] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);

  const onDirtyChangeRef = useRef(onDirtyChange);
  onDirtyChangeRef.current = onDirtyChange;
  useEffect(() => {
    onDirtyChangeRef.current?.(dirty);
  }, [dirty]);

  const clientErrors = useMemo(
    () => (attempted ? validateEnvironmentDraft(draft, storedRef.current) : {}),
    [attempted, draft]
  );
  const errors = useMemo(
    () => ({ ...serverErrors, ...clientErrors }),
    [serverErrors, clientErrors]
  );

  // After a refused save, focus the first invalid input (tools holding an
  // error are already forced open, so their inputs exist by now).
  useEffect(() => {
    if (focusTick === 0) return;
    rootRef.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
  }, [focusTick]);

  function update(patch: Partial<EnvironmentDraft>) {
    setDraft((prev) => ({ ...prev, ...patch }));
    setDirty(true);
    setServerErrors({});
    setRefusedRunner(null);
    setFormError(null);
  }

  async function save() {
    setAttempted(true);
    setFormError(null);
    setServerErrors({});
    setRefusedRunner(null);
    if (Object.keys(validateEnvironmentDraft(draft, storedRef.current)).length > 0) {
      setFocusTick((n) => n + 1);
      return;
    }
    setSaving(true);
    try {
      const saved = await onSubmit(environmentBodyOf(draft, storedRef.current));
      if (saved) {
        if (mode === "edit") storedRef.current = saved;
        // Same rows, same keys: a tool open before the save stays open.
        setDraft(carryDraftKeys(saved, draft));
        setDirty(false);
        setAttempted(false);
      }
    } catch (e) {
      const refusal = environmentRefusalOf(e, draft);
      if (refusal) {
        setServerErrors(refusal);
        setRefusedRunner(refusalRunnerId(e));
        setFocusTick((n) => n + 1);
      } else if (isUnreadable422(e)) {
        setFormError(ENVIRONMENT_VALIDATION_TEXT);
      } else {
        setFormError(apiErrorText(e, "Failed to save the environment"));
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <div ref={rootRef} className="mx-auto flex w-full flex-col gap-5" style={{ maxWidth: 960 }}>
          {header}
          <Card header={{ title: "Environment" }}>
            <div className="flex flex-col gap-4">
              <Input
                id="environment-display-name"
                label="Display name"
                value={draft.displayName}
                placeholder="Python sandbox"
                error={errors.display_name}
                onChange={(e) => update({ displayName: e.target.value })}
              />
              <Input
                id="environment-base-image"
                label="Base image"
                value={draft.baseImage}
                className="font-mono"
                spellCheck={false}
                autoComplete="off"
                helper="Any registry; the image must be apt-based (Debian or Ubuntu)."
                error={errors.base_image}
                onChange={(e) => update({ baseImage: e.target.value })}
              />
              <Toggle
                id="environment-enabled"
                label="Enabled"
                checked={draft.enabled}
                onChange={(enabled) => update({ enabled })}
              />
              {runsOnSlot}
            </div>
          </Card>

          <EnvironmentSizeCard
            draft={draft}
            errors={errors}
            runner={runner}
            refusedRunnerId={refusedRunner}
            onChange={update}
          />

          {statusSlot}

          <Card header={{ title: "Packages" }}>
            <PackagesEditor
              packages={draft.packages}
              errors={errors}
              automatic={[
                ...(draft.pythonEnabled
                  ? PYTHON_PREREQUISITES.map((name) => ({ name, reason: "added for Python" }))
                  : []),
                ...(draft.nodeEnabled
                  ? NODE_PREREQUISITES.map((name) => ({ name, reason: "added for Node.js" }))
                  : []),
              ]}
              onChange={(packages) => update({ packages })}
            />
          </Card>

          <LanguagePackagesCard draft={draft} errors={errors} onChange={update} />

          <EnvironmentFilesCard draft={draft} errors={errors} onChange={update} />
          <EnvironmentDaemonsCard draft={draft} errors={errors} onChange={update} />

          <Card header={{ title: "Sessions" }}>
            <EnvironmentSettingsFields draft={draft} errors={errors} onChange={update} />
          </Card>

          <Card header={{ title: "Tools" }}>
            <ToolsEditor
              tools={draft.tools}
              errors={errors}
              onChange={(tools) => update({ tools })}
            />
          </Card>

          {helpersSlot}

          {formError && (
            <p
              role="alert"
              data-testid="environment-form-error"
              className="text-sm"
              style={{ color: "var(--color-error)" }}
            >
              {formError}
            </p>
          )}
        </div>
      </div>

      <StickySaveBar
        mode={mode}
        dirty={dirty}
        saving={saving}
        onCancel={onCancel}
        onSave={save}
        saveLabel={mode === "create" ? "Create environment" : "Save"}
        savingLabel={mode === "create" ? "Creating…" : "Saving…"}
        cancelAlwaysEnabled
        note={
          mode === "create"
            ? "Nothing is created until you press Create."
            : dirty
              ? "Unsaved changes"
              : ""
        }
      />
    </div>
  );
}
