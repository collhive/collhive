"use client";

import type { CatalogEntry, DefinitionPreviewResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { SandboxRefusalText } from "@/app/admin/_components/SandboxRefusalText";
import { useClient } from "@/lib/client";
import { definitionErrorText, importedRecordRoute, isDisplayNameTaken } from "@/lib/definitions";
import { needsGpu } from "@/lib/sandboxGpus";
import { refusalRunnerId } from "@/lib/sandboxRefusal";
import { needsAsk } from "@/lib/sandboxSizes";
import { DefinitionPreview } from "./DefinitionPreview";
import { DefinitionRunsOn } from "./DefinitionRunsOn";

/**
 * Preview and use one catalogue definition at one version. Preview downloads
 * exactly the files the catalogue lists, verifies their size and sha256, and shows what the
 * import preview shows; "Use this definition" then creates the record (disabled; a service also
 * unpublished) with the source as provenance. A taken name keeps the panel open and asks for
 * another.
 */
export function CatalogEntryUse({
  entry,
  onUsed,
}: {
  entry: CatalogEntry;
  onUsed: (route: string) => void;
}) {
  const client = useClient();
  const [version, setVersion] = useState(entry.latest_version ?? "");
  const [preview, setPreview] = useState<DefinitionPreviewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  // The runner whose maximum refused the import: the refusal links to its settings.
  const [refusalRunner, setRefusalRunner] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [using, setUsing] = useState(false);
  // "" is the default runner; only a deliberate choice is sent.
  const [runnerId, setRunnerId] = useState("");

  const pick = {
    source_id: entry.source_id,
    kind: entry.kind,
    definition_id: entry.id,
    version,
  };

  async function runPreview() {
    setRunnerId("");
    setLoading(true);
    setRefusal(null);
    setRefusalRunner(null);
    setPreview(null);
    try {
      const read = await client.admin.previewCatalogDefinition(pick);
      setPreview(read);
      setName(read.name);
    } catch (e) {
      setRefusal(definitionErrorText(e, "The definition could not be read."));
    } finally {
      setLoading(false);
    }
  }

  async function use() {
    setUsing(true);
    setRefusal(null);
    setRefusalRunner(null);
    setNameError(null);
    try {
      const created = await client.admin.createFromCatalogDefinition({
        ...pick,
        display_name: name.trim() || undefined,
        ...(runnerId ? { runner_id: runnerId } : {}),
      });
      onUsed(importedRecordRoute(created.kind, created.server_id));
    } catch (e) {
      if (isDisplayNameTaken(e)) {
        setNameError("A tool source with that name already exists. Choose another name.");
      } else {
        setRefusal(definitionErrorText(e, "The definition could not be used."));
        setRefusalRunner(refusalRunnerId(e));
      }
    } finally {
      setUsing(false);
    }
  }

  const sizeAsk = preview ? needsAsk(preview.kind, preview.needs) : null;
  // The GPU it asks for: only runners that can serve it are choosable.
  const gpuAsk = preview ? needsGpu(preview.needs) : null;
  return (
    <div className="flex flex-col gap-3" data-testid={`catalog-use-${entry.source_id}-${entry.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        {entry.versions.length > 1 && (
          <label className="flex items-center gap-2 text-xs">
            <span style={{ color: "var(--color-text-muted)" }}>Version</span>
            <select
              aria-label={`Version of ${entry.name}`}
              value={version}
              onChange={(e) => {
                setVersion(e.target.value);
                setPreview(null);
              }}
              className="rounded-none px-2 py-1 text-xs"
              style={{
                background: "transparent",
                color: "var(--color-text-primary)",
                border: "1px solid var(--color-border-dark)",
              }}
            >
              {entry.versions.map((v) => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </select>
          </label>
        )}
        <Btn
          variant="ghost"
          size="sm"
          disabled={!version || loading}
          data-agent-id={`btn-preview-definition-${entry.id}`}
          onClick={() => void runPreview()}
        >
          {loading ? "Downloading..." : "Preview definition"}
        </Btn>
      </div>
      {refusal && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          <SandboxRefusalText message={refusal} runnerId={refusalRunner} />
        </p>
      )}
      {preview && (
        <>
          <DefinitionPreview preview={preview} />
          <Input
            label="Display name"
            id={`use-definition-name-${entry.id}`}
            value={name}
            error={nameError ?? undefined}
            helper="What the record is called in CollHive. The definition suggests one."
            onChange={(e) => {
              setName(e.target.value);
              setNameError(null);
            }}
          />
          {(sizeAsk || gpuAsk) && (
            <DefinitionRunsOn
              id={`use-definition-runs-on-${entry.id}`}
              ask={sizeAsk}
              gpu={gpuAsk}
              value={runnerId}
              onChange={setRunnerId}
            />
          )}
          <div>
            <Btn
              data-agent-id={`btn-use-definition-${entry.id}`}
              disabled={!preview.compatible || !name.trim() || using}
              onClick={() => void use()}
            >
              {using ? "Creating..." : "Use this definition"}
            </Btn>
          </div>
        </>
      )}
    </div>
  );
}
