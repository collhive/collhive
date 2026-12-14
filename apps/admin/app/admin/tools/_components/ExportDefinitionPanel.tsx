"use client";

import type { ServiceRevisionSummary } from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { useClient } from "@/lib/client";
import {
  DEFAULT_EXPORT_VERSION,
  definitionErrorText,
  definitionRefusalOf,
  downloadBlob,
  suggestDefinitionId,
} from "@/lib/definitions";
import { versionLabel } from "@/lib/services";

/**
 * Export definition: download a workspace or service as a definition
 * file (a zip) to keep, share or put in the company's own source. The settings are the
 * live ones; secret values, the OAuth client and `enabled` are never in it. The id is
 * suggested from the display name and the version from the import (else 1.0.0); both are
 * editable. For a service the code is the published version's unless another is chosen.
 *
 * An inline panel, not a dialog: it holds typed input, which a modal may not.
 */
export function ExportDefinitionPanel({
  kind,
  recordId,
  displayName,
  importedVersion,
  publishedRevisionId,
  onClose,
}: {
  kind: "workspace" | "service";
  recordId: string;
  displayName: string;
  /** The version the record was imported at, the export's default. */
  importedVersion?: string | null;
  /** A service's published version (the default code). */
  publishedRevisionId?: string | null;
  onClose: () => void;
}) {
  const client = useClient();
  const [definitionId, setDefinitionId] = useState(() =>
    suggestDefinitionId(displayName, kind === "service" ? "service" : "workspace")
  );
  const [version, setVersion] = useState(importedVersion || DEFAULT_EXPORT_VERSION);
  const [revisions, setRevisions] = useState<ServiceRevisionSummary[]>([]);
  // "" = the default: the published version, else the draft.
  const [revisionId, setRevisionId] = useState("");
  const [idError, setIdError] = useState<string | null>(null);
  const [versionError, setVersionError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (kind !== "service") return;
    let cancelled = false;
    client.admin
      .listServiceRevisions(recordId)
      .then((list) => {
        if (!cancelled) setRevisions([...list].sort((a, b) => b.number - a.number));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [client, kind, recordId]);

  async function download() {
    setBusy(true);
    setIdError(null);
    setVersionError(null);
    setError(null);
    const params = { definition_id: definitionId.trim(), version: version.trim() };
    try {
      const done =
        kind === "service"
          ? await client.admin.exportServiceDefinition(recordId, {
              ...params,
              revision_id: revisionId || undefined,
            })
          : await client.admin.exportEnvironmentDefinition(recordId, params);
      downloadBlob(done.blob, done.filename ?? `${params.definition_id}-${params.version}.zip`);
    } catch (e) {
      const refusal = definitionRefusalOf(e);
      if (refusal?.field === "definition_id") setIdError(refusal.message);
      else if (refusal?.field === "version") setVersionError(refusal.message);
      else setError(definitionErrorText(e, "The export failed."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <InlinePanel title="Export definition" onClose={onClose}>
      <div className="flex flex-col gap-4" data-testid="export-definition-panel">
        <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          Downloads a zip with this {kind === "service" ? "service's code and" : "workspace's"}{" "}
          current settings. Secret values, the OAuth client and the enabled switch are never
          included{kind === "service" ? "; the secrets are listed by name." : "."}
        </p>
        <div
          className="grid gap-4"
          style={{ gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))" }}
        >
          <Input
            label="Definition id"
            id="export-definition-id"
            value={definitionId}
            error={idError ?? undefined}
            helper="Lower-case letters, digits and hyphens. Identifies the definition elsewhere."
            onChange={(e) => setDefinitionId(e.target.value)}
          />
          <Input
            label="Version"
            id="export-definition-version"
            value={version}
            error={versionError ?? undefined}
            helper="A semantic version, like 1.2.0."
            onChange={(e) => setVersion(e.target.value)}
          />
          {kind === "service" && (
            <Select
              label="Code to export"
              id="export-definition-revision"
              value={revisionId}
              helper="The published version unless you choose another."
              onChange={(e) => setRevisionId(e.target.value)}
            >
              <option value="">
                {publishedRevisionId ? "Published version" : "Current draft (nothing is published)"}
              </option>
              {revisions.map((r) => (
                <option key={r.id} value={r.id}>
                  {versionLabel(r.number)}
                  {r.id === publishedRevisionId ? " (published)" : ""}
                  {r.status !== "succeeded" ? ` (${r.status})` : ""}
                </option>
              ))}
            </Select>
          )}
        </div>
        {error && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
        <div className="flex gap-2">
          <Btn
            data-agent-id="btn-download-definition"
            disabled={busy}
            onClick={() => {
              download().catch(() => {});
            }}
          >
            {busy ? "Preparing..." : "Download"}
          </Btn>
          <Btn variant="ghost" onClick={onClose}>
            Cancel
          </Btn>
        </div>
      </div>
    </InlinePanel>
  );
}
