"use client";

import { ApiError } from "@collhive/api-client";
import type { TenantAuthSources, TenantConfigAdminResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlineEditorBand } from "@/app/admin/_components/InlineEditorBand";
import { SegmentedControl } from "@/app/admin/_components/SegmentedControl";
import { useClient } from "@/lib/client";

const AUTH_SOURCES_LABELS: Record<TenantAuthSources, string> = {
  local: "Local only — email + password",
  oidc: "SSO only",
  both: "Both — local and SSO",
};

// One-line-per-option copy, condensed from the retired AuthSourcesModal's
// fuller three-line descriptions to fit this card at zero scroll (the
// inline-editor pattern).
const OPTIONS: Array<{ value: TenantAuthSources; label: string; description: string }> = [
  { value: "local", label: "Local only", description: "Email + password sign-in. SSO is off." },
  {
    value: "oidc",
    label: "SSO only",
    description: "Single sign-on only (the bootstrap admin can always recover via local sign-in).",
  },
  {
    value: "both",
    label: "Both",
    description: "Local sign-in and the SSO button are both offered.",
  },
];

/**
 * The "Change" authentication control — guarded-setting inline editor (the
 * no-modal patterns, the maintainer's split pattern
 * rule: a setting with a server guard rail expands inline behind Change,
 * Confirm/Cancel, rather than an always-on edit mode). Replaces
 * `AuthSourcesModal`.
 *
 * Now built on the real shared `SegmentedControl`
 * primitive (arrow-key navigation, roving `tabIndex`) wrapped in the real
 * `InlineEditorBand` (its own Cancel/Save footer, Escape-to-cancel policy)
 * — the first cut of this file hand-rolled both instead, reasoning that
 * `SegmentedControl` has no way to attach a per-option `data-agent-id`.
 * That's still true, but it's not a reason to duplicate the primitive:
 * this is a plain 3-way PICK with nothing typed to lose, exactly the
 * shape `InlineEditorBand`'s own docs single out as the case its default
 * `dirty={false}` (Escape always cancels) is right for — identical to
 * Users' own "Change role" band. Tests/e2e target an option by its role
 * and visible label (`getByRole("radio", { name: "SSO only" })`) instead
 * of a bespoke id.
 */
export function AuthSourcesChange({
  current,
  onChanged,
}: {
  current: TenantAuthSources;
  onChanged: (updated: TenantConfigAdminResponse) => void;
}) {
  const client = useClient();
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState<TenantAuthSources>(current);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function openChange() {
    setValue(current);
    setError(null);
    setOpen(true);
  }

  function cancel() {
    setOpen(false);
    setError(null);
    document.getElementById("set-auth-sources-open")?.focus();
  }

  async function submit() {
    setSaving(true);
    setError(null);
    try {
      const updated = await client.admin.patchAuthSources({ auth_sources: value });
      onChanged(updated);
      setOpen(false);
      document.getElementById("set-auth-sources-open")?.focus();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setError(e.message || "Cannot switch to this setting.");
      } else {
        setError(e instanceof Error ? e.message : "Failed to change authentication setting");
      }
    } finally {
      setSaving(false);
    }
  }

  const selected = OPTIONS.find((o) => o.value === value);

  return (
    <div
      className="rounded-none px-3.5 py-3"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        border: "1px solid var(--color-border-dark)",
      }}
    >
      <div className="flex items-center justify-between gap-4">
        <span className="text-sm text-[var(--color-text-primary)]">
          {AUTH_SOURCES_LABELS[current]}
        </span>
        <Btn
          variant="ghost"
          size="sm"
          id="set-auth-sources-open"
          data-agent-id="set-auth-sources-open"
          onClick={openChange}
        >
          Change
        </Btn>
      </div>

      {open && (
        <div className="mt-3">
          <InlineEditorBand
            onCancel={cancel}
            onSave={submit}
            saving={saving}
            saveDisabled={saving || value === current}
          >
            <div className="flex flex-col gap-2">
              <SegmentedControl
                aria-label="Authentication method"
                options={OPTIONS.map(({ value: v, label }) => ({ value: v, label }))}
                value={value}
                onChange={setValue}
              />
              {selected && (
                <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
                  {selected.description}
                </p>
              )}
              {error && (
                <p
                  data-agent-id="set-auth-sources-error"
                  className="text-xs"
                  style={{ color: "var(--color-error)" }}
                >
                  {error}
                </p>
              )}
            </div>
          </InlineEditorBand>
        </div>
      )}
    </div>
  );
}
