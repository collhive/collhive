"use client";

import { Btn } from "@/app/admin/_components/Btn";
import { DEDICATED_WARNING } from "@/lib/sandboxGpus";

/**
 * The in-place confirmation of dedicating a runner to GPU sandboxes: the warning
 * again, with Save and Cancel, shown instead of saving the moment the admin saves with the box
 * newly checked. Nothing is sent until they confirm.
 */
export function SandboxRunnerDedicatedConfirm({
  busy,
  onConfirm,
  onCancel,
}: {
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <fieldset
      className="m-0 flex min-w-0 flex-col gap-2 p-3 text-[13px]"
      data-testid="sandbox-runner-dedicated-confirm"
      style={{ border: "1px solid var(--color-warning)" }}
    >
      <legend className="sr-only">Confirm dedicating the runner to GPU sandboxes</legend>
      <span style={{ color: "var(--color-text-primary)" }}>{DEDICATED_WARNING}</span>
      <div className="flex gap-2">
        <Btn size="sm" disabled={busy} onClick={onConfirm}>
          {busy ? "Saving..." : "Save"}
        </Btn>
        <Btn variant="ghost" size="sm" disabled={busy} onClick={onCancel}>
          Cancel
        </Btn>
      </div>
    </fieldset>
  );
}
