"use client";

import type { SystemConfigPatch, SystemConfigResponse } from "@collhive/types";
import { AlertTriangle } from "lucide-react";
import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import {
  SANDBOX_CEILING_MAX,
  SANDBOX_CEILING_MIN,
  sandboxCeilingError,
  sandboxCeilingFromInput,
} from "@/lib/sandboxCeiling";
import { Toggle } from "./Toggle";

const inputClass =
  "rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export function PlatformTab({
  config,
  draft,
  saveError,
  onDraftChange,
}: {
  config: SystemConfigResponse | null;
  draft: SystemConfigPatch;
  saveError: string | null;
  onDraftChange: (patch: Partial<SystemConfigPatch>) => void;
}) {
  return (
    <div>
      {saveError && (
        <p className="mb-4 text-xs" style={{ color: "var(--color-error)" }}>
          {saveError}
        </p>
      )}
      <div className="grid grid-cols-[repeat(auto-fit,minmax(min(20rem,100%),1fr))] gap-8">
        <div className="space-y-6">
          <Field label="Update Channel" id="system-update-channel">
            <select
              id="system-update-channel"
              className={inputClass}
              style={inputStyle}
              value={draft.update_channel ?? "stable"}
              onChange={(e) =>
                onDraftChange({
                  update_channel: e.target.value as SystemConfigPatch["update_channel"],
                })
              }
            >
              <option value="stable">Stable</option>
              <option value="beta">Beta</option>
            </select>
          </Field>
          <Input
            label="Maximum running sandboxes (all environments)"
            id="system-environment-max-sandboxes-total"
            type="number"
            inputMode="numeric"
            min={SANDBOX_CEILING_MIN}
            max={SANDBOX_CEILING_MAX}
            step={1}
            value={draft.environment_max_sandboxes_total ?? ""}
            onChange={(e) =>
              onDraftChange({
                environment_max_sandboxes_total: sandboxCeilingFromInput(e.target.value),
              })
            }
            error={sandboxCeilingError(draft.environment_max_sandboxes_total)}
            helper={`How many execution-environment sandboxes may run at once, across every environment (${SANDBOX_CEILING_MIN}–${SANDBOX_CEILING_MAX}). Each environment's own instance limit applies too.`}
          />
        </div>

        <div className="space-y-6">
          <div
            className="space-y-4 rounded-none border p-5"
            style={{
              background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
              borderColor: "var(--color-border-dark)",
            }}
          >
            <Toggle
              id="toggle-maintenance-mode"
              checked={draft.maintenance_mode ?? false}
              onChange={(v) => onDraftChange({ maintenance_mode: v })}
              label="Maintenance Mode"
            />
            {draft.maintenance_mode && (
              <div className="space-y-2">
                <Field label="Maintenance Message" id="system-maintenance-message">
                  <textarea
                    id="system-maintenance-message"
                    rows={2}
                    className={inputClass}
                    style={{ ...inputStyle, resize: "none" }}
                    value={draft.maintenance_message ?? ""}
                    onChange={(e) => onDraftChange({ maintenance_message: e.target.value })}
                    placeholder="System is under maintenance. Please try again later."
                  />
                </Field>
              </div>
            )}
            <Toggle
              id="system-offline-mode"
              checked={draft.offline_mode ?? false}
              onChange={(v) => onDraftChange({ offline_mode: v })}
              label="Offline Mode"
            />
          </div>

          {draft.maintenance_mode && (
            <div
              className="flex items-start gap-3 rounded-none border p-4"
              style={{
                background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
                borderColor: "color-mix(in srgb, var(--color-warm-authority) 20%, transparent)",
              }}
            >
              <AlertTriangle
                size={16}
                style={{ color: "var(--color-accent-text)", marginTop: 1 }}
              />
              <p className="text-xs" style={{ color: "var(--color-accent-text)" }}>
                Maintenance mode blocks all employee chat requests. Studio access is unaffected.
              </p>
            </div>
          )}

          {config && (
            <div
              className="rounded-none border p-5"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                borderColor: "var(--color-border-dark)",
              }}
            >
              <p
                className="mb-3 text-xs font-semibold uppercase tracking-wider"
                style={{ color: "var(--color-text-muted)" }}
              >
                Version Info
              </p>
              <div className="space-y-2">
                {[
                  ["Platform Version", config.platform_version],
                  ["Last Migration", config.last_migration ?? "—"],
                  ["Updated At", new Date(config.updated_at).toLocaleString()],
                ].map(([k, v]) => (
                  <div key={k} className="flex flex-wrap items-center justify-between gap-x-3">
                    <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                      {k}
                    </span>
                    <span className="font-mono text-xs text-[var(--color-text-primary)] [overflow-wrap:anywhere]">
                      {v}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
