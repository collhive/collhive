"use client";

import type { DefinitionChange, DefinitionUpdatePreview, UpdateAvailable } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { DefinitionChangeList } from "./DefinitionChangeList";

/**
 * "Update available: vX.Y.Z" on a service or workspace page. It is computed from
 * the source's cached catalogue; nothing is fetched until Review update. The review shows the
 * code diff (services), the package differences and the settings. Nothing is ever applied
 * automatically:
 *  - a service: "Create draft from vX" saves the new code and packages as a new unpublished
 *    version (publish it under Versions when it works); the live settings that differ - network,
 *    sign-in, limits - stay as they are until each is applied with its own button;
 *  - a workspace: "Apply update" is one audited change of the whole definition.
 */
export function DefinitionUpdateNote({
  kind,
  serverId,
  update,
  onChanged,
}: {
  kind: "service" | "workspace";
  serverId: string;
  update: UpdateAvailable;
  onChanged: () => void;
}) {
  const client = useClient();
  const [preview, setPreview] = useState<DefinitionUpdatePreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [remaining, setRemaining] = useState<DefinitionChange[] | null>(null);
  const [applying, setApplying] = useState<string | null>(null);

  async function review() {
    setLoading(true);
    setError(null);
    try {
      setPreview(
        kind === "service"
          ? await client.admin.previewServiceUpdate(serverId, update.version)
          : await client.admin.previewEnvironmentUpdate(serverId, update.version)
      );
    } catch (e) {
      setError(definitionErrorText(e, "The update could not be read."));
    } finally {
      setLoading(false);
    }
  }

  async function apply() {
    setWorking(true);
    setError(null);
    try {
      if (kind === "service") {
        const result = await client.admin.updateServiceFromDefinition(serverId, update.version);
        setRemaining(result.setting_changes ?? []);
        setDone(
          `Draft created from ${update.version}. Try it, then publish it under Versions; employees keep the published version until then.`
        );
      } else {
        const result = await client.admin.updateEnvironmentFromDefinition(serverId, update.version);
        setDone(
          `Updated to ${update.version}.${
            result.suggested_network_allowlist
              ? ` Your site list was kept; this version suggests: ${result.suggested_network_allowlist.join(", ")}.`
              : ""
          }`
        );
      }
      setPreview(null);
      onChanged();
    } catch (e) {
      setError(definitionErrorText(e, "The update failed."));
    } finally {
      setWorking(false);
    }
  }

  async function applySetting(field: string) {
    setApplying(field);
    setError(null);
    try {
      const result = await client.admin.applyServiceUpdateSettings(serverId, {
        version: update.version,
        fields: [field],
      });
      setRemaining(result.setting_changes ?? []);
      onChanged();
    } catch (e) {
      setError(definitionErrorText(e, "That setting could not be applied."));
    } finally {
      setApplying(null);
    }
  }

  return (
    <div
      className="flex flex-col gap-3 p-3"
      data-testid="definition-update-note"
      style={{
        background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
      }}
    >
      {!done && (
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
            Update available: v{update.version}
          </span>
          <span className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
            from {update.source_name}
          </span>
          {!preview && (
            <Btn
              variant="ghost"
              size="sm"
              disabled={loading}
              data-agent-id="btn-review-update"
              onClick={() => void review()}
            >
              {loading ? "Downloading..." : "Review update"}
            </Btn>
          )}
        </div>
      )}
      {error && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      {done && (
        <p role="status" className="text-sm" style={{ color: "var(--color-text-primary)" }}>
          {done}
        </p>
      )}

      {preview && (
        <div className="flex flex-col gap-4" data-testid="definition-update-review">
          {preview.code_diff && (
            <div className="flex flex-col gap-1">
              <span
                className="text-[11px] font-semibold"
                style={{ color: "var(--color-text-muted)" }}
              >
                Code
                {preview.code_diff.truncated ? " (cut short)" : ""}
              </span>
              <pre
                data-testid="update-code-diff"
                className="max-h-72 overflow-auto whitespace-pre p-3 font-mono text-xs"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                  border: "1px solid var(--color-border-dark)",
                  color: "var(--color-text-primary)",
                }}
              >
                {preview.code_diff.text}
              </pre>
            </div>
          )}
          {!preview.code_changed && kind === "service" && (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              The code is the same as your draft.
            </p>
          )}
          <DefinitionChangeList
            title="Packages"
            changes={preview.package_changes.filter((c) => c.field !== "daemons")}
          />
          <DefinitionChangeList
            title="Daemons"
            changes={preview.package_changes.filter((c) => c.field === "daemons")}
          />
          {preview.package_changes.some((c) => c.field === "daemons") && (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Daemons are saved in the draft with the code and run once it is published.
            </p>
          )}
          <DefinitionChangeList title="Workspace" changes={preview.workspace_changes} />
          {preview.suggested_network_allowlist && (
            <p
              className="text-xs"
              data-testid="suggested-sites"
              style={{ color: "var(--color-text-secondary)" }}
            >
              This version suggests limiting internet access to{" "}
              {preview.suggested_network_allowlist.join(", ")}. Updating keeps your own site list;
              change it on the workspace if you want the suggestion.
            </p>
          )}
          <DefinitionChangeList
            title="Settings (applied only when you ask)"
            changes={preview.setting_changes}
            applying={applying}
            onApply={(field) => void applySetting(field)}
          />
          {preview.secrets_missing.length > 0 && (
            <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
              This version reads secrets that are not set yet: {preview.secrets_missing.join(", ")}.
            </p>
          )}
          <div className="flex gap-2">
            <Btn data-agent-id="btn-apply-update" disabled={working} onClick={() => void apply()}>
              {working
                ? "Working..."
                : kind === "service"
                  ? `Create draft from v${update.version}`
                  : "Apply update"}
            </Btn>
            <Btn variant="ghost" onClick={() => setPreview(null)}>
              Cancel
            </Btn>
          </div>
        </div>
      )}

      {done && remaining && remaining.length > 0 && (
        <DefinitionChangeList
          title="Settings not applied"
          changes={remaining}
          applying={applying}
          onApply={(field) => void applySetting(field)}
        />
      )}
    </div>
  );
}
