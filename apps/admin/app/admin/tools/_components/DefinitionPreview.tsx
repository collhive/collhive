"use client";

import type { DefinitionPreviewResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { fileSizeLabel, needLines, shortHash } from "@/lib/definitions";
import { fileHostOf, fileNameOf } from "@/lib/environmentFiles";
import { needsGpuText } from "@/lib/sandboxGpus";
import { needsSizeText } from "@/lib/sandboxSizes";

/**
 * What a definition file is and needs: its name, kind, version and id,
 * what importing it asks for, the files with their hashes and, for a service, the code
 * read-only (the admin sees it before it exists as a draft). A definition this CollHive
 * cannot run says why instead of offering the import.
 */
export function DefinitionPreview({ preview }: { preview: DefinitionPreviewResponse }) {
  const lines = needLines(preview);
  // The size the definition asks for; absent when it states none.
  const size = needsSizeText(preview.kind, preview.needs);
  // The GPU it asks for, a workspace only.
  const gpu = needsGpuText(preview.needs);
  // The pinned build-time files a workspace downloads when its image is built.
  const downloads = preview.needs.files ?? [];
  return (
    <div className="flex flex-col gap-3" data-testid="definition-preview">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
          {preview.name}
        </span>
        <Pill variant="muted">{preview.kind === "service" ? "Service" : "Workspace"}</Pill>
        <span className="font-mono text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {preview.id} {preview.version}
        </span>
      </div>
      {preview.description && (
        <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          {preview.description}
        </p>
      )}
      {!preview.compatible && preview.incompatible && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {preview.incompatible.message}
        </p>
      )}

      {size && (
        <p
          className="text-[13px]"
          data-testid="definition-size"
          style={{ color: "var(--color-text-primary)" }}
        >
          {size}
        </p>
      )}

      {gpu && (
        <p
          className="text-[13px]"
          data-testid="definition-gpu"
          style={{ color: "var(--color-text-primary)" }}
        >
          {gpu}
        </p>
      )}

      <dl className="grid gap-x-4 gap-y-1 text-[13px]" style={{ gridTemplateColumns: "auto 1fr" }}>
        {lines.map((line) => (
          <div key={line.label} className="contents">
            <dt style={{ color: "var(--color-text-muted)" }}>{line.label}</dt>
            <dd className="font-mono text-xs" style={{ color: "var(--color-text-primary)" }}>
              {line.value}
            </dd>
          </div>
        ))}
      </dl>

      {downloads.length > 0 && (
        <div className="flex flex-col gap-1" data-testid="definition-downloads">
          <span className="text-[11px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
            Downloads {downloads.length} {downloads.length === 1 ? "file" : "files"} when the image
            is built
          </span>
          <ul className="flex flex-col gap-0.5 font-mono text-xs">
            {downloads.map((f) => (
              <li key={f.path} style={{ color: "var(--color-text-primary)" }}>
                {fileNameOf(f.url)} · {fileHostOf(f.url)} · {f.path}
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="flex flex-col gap-1">
        <span className="text-[11px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
          Files
        </span>
        <ul className="flex flex-col gap-0.5 text-xs">
          {preview.files.map((file) => (
            <li key={file.path} className="flex flex-wrap gap-3 font-mono">
              <span style={{ color: "var(--color-text-primary)" }}>{file.path}</span>
              <span style={{ color: "var(--color-text-muted)" }}>{fileSizeLabel(file.size)}</span>
              <span style={{ color: "var(--color-text-muted)" }} title={file.sha256}>
                sha256 {shortHash(file.sha256)}
              </span>
            </li>
          ))}
        </ul>
      </div>

      {preview.source != null && (
        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
            Code ({preview.entry}), read-only
          </span>
          <pre
            data-testid="definition-source"
            className="max-h-72 overflow-auto whitespace-pre p-3 font-mono text-xs"
            style={{
              background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
              border: "1px solid var(--color-border-dark)",
              color: "var(--color-text-primary)",
            }}
          >
            {preview.source}
          </pre>
        </div>
      )}
    </div>
  );
}
