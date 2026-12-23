"use client";

import type { DefinitionPreviewResponse } from "@collhive/types";
import { useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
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
 * Import definition: pick a definition file (a zip, or a workspace's bare
 * `definition.yaml`), read what it is and needs, name the record and import it. A preview
 * writes nothing; refusals show inline, naming the path into the definition. The record is
 * created disabled (a service also unpublished), and `onImported` gets the route of its
 * page. A taken display name keeps the panel open and asks for another (409).
 *
 * An inline panel, not a dialog: it holds typed input, which a modal may not.
 */
export function ImportDefinitionPanel({
  onClose,
  onImported,
}: {
  onClose: () => void;
  onImported: (route: string) => void;
}) {
  const client = useClient();
  const fileInput = useRef<HTMLInputElement>(null);
  // The newest pick: an older preview answering late must not replace it.
  const latestPick = useRef(0);
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<DefinitionPreviewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  // The runner whose maximum refused the import: the refusal links to its settings.
  const [refusalRunner, setRefusalRunner] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);
  // "" is the default runner; only a deliberate choice is sent.
  const [runnerId, setRunnerId] = useState("");

  async function choose(picked: File | undefined) {
    const pick = ++latestPick.current;
    setPreview(null);
    setRefusal(null);
    setRefusalRunner(null);
    setNameError(null);
    setRunnerId("");
    setFile(picked ?? null);
    setLoading(false);
    if (!picked) return;
    setLoading(true);
    try {
      const read = await client.admin.previewDefinition(picked);
      if (pick !== latestPick.current) return;
      setPreview(read);
      setName(read.name);
    } catch (e) {
      if (pick !== latestPick.current) return;
      setRefusal(definitionErrorText(e, "The file could not be read."));
    } finally {
      if (pick === latestPick.current) setLoading(false);
    }
  }

  async function runImport() {
    if (!file || !preview) return;
    setImporting(true);
    setRefusal(null);
    setRefusalRunner(null);
    setNameError(null);
    try {
      const created = await client.admin.importDefinition(
        file,
        name.trim() || undefined,
        runnerId || undefined
      );
      onImported(importedRecordRoute(created.kind, created.server_id));
    } catch (e) {
      if (isDisplayNameTaken(e)) {
        setNameError("A tool source with that name already exists. Choose another name.");
        document.getElementById("import-definition-name")?.focus();
      } else {
        setRefusal(definitionErrorText(e, "The import failed."));
        setRefusalRunner(refusalRunnerId(e));
      }
    } finally {
      setImporting(false);
    }
  }

  const sizeAsk = preview ? needsAsk(preview.kind, preview.needs) : null;
  // The GPU it asks for: only runners that can serve it are choosable.
  const gpuAsk = preview ? needsGpu(preview.needs) : null;
  const canImport = !!preview?.compatible && name.trim().length > 0 && !importing;
  return (
    <InlinePanel title="Import definition" onClose={onClose} dirty={!!file}>
      <div className="flex flex-col gap-4" data-testid="import-definition-panel">
        <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          A definition is a zip of <span className="font-mono">definition.yaml</span>, a service's
          code file and an optional README, or a workspace's bare{" "}
          <span className="font-mono">definition.yaml</span>. Nothing is created until you import,
          and the record starts disabled
          {" (a service also unpublished)"}.
        </p>
        <div className="flex flex-col gap-1">
          <label
            htmlFor="import-definition-file"
            className="text-[11px] font-semibold"
            style={{ color: "var(--color-text-secondary)" }}
          >
            Definition file
          </label>
          <input
            ref={fileInput}
            id="import-definition-file"
            data-agent-id="input-import-definition-file"
            type="file"
            accept=".zip,.yaml,.yml,application/zip"
            className="text-xs"
            onChange={(e) => {
              choose(e.target.files?.[0]).catch(() => {});
            }}
          />
        </div>

        {loading && (
          <p role="status" className="text-sm" style={{ color: "var(--color-text-muted)" }}>
            Reading the definition...
          </p>
        )}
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
              id="import-definition-name"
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
                id="import-definition-runs-on"
                ask={sizeAsk}
                gpu={gpuAsk}
                value={runnerId}
                onChange={setRunnerId}
              />
            )}
            <div className="flex gap-2">
              <Btn
                data-agent-id="btn-import-definition"
                disabled={!canImport}
                onClick={() => {
                  runImport().catch(() => {});
                }}
              >
                {importing ? "Importing..." : "Import"}
              </Btn>
              <Btn variant="ghost" onClick={onClose}>
                Cancel
              </Btn>
            </div>
          </>
        )}
      </div>
    </InlinePanel>
  );
}
