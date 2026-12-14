"use client";

import type { DefinitionProvenance } from "@collhive/types";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { fileSizeLabel, shortHash } from "@/lib/definitions";

/**
 * Where a record was imported from: the definition's id and version, who
 * imported it and when, and the files with their sha256 (so a checked download can be
 * compared). `compact` is the one line for a service version's row.
 */
export function DefinitionOrigin({
  origin,
  compact = false,
}: {
  origin: DefinitionProvenance;
  compact?: boolean;
}) {
  const by = origin.imported_by_name ? ` by ${origin.imported_by_name}` : "";
  const where = origin.source_name ?? origin.source;
  const from = where ? ` from ${where}` : " from a file";
  const verb = origin.action === "update" ? "Updated" : "Imported";
  const summary = `${verb}${from}: ${origin.definition_id} ${origin.definition_version}${by}`;
  if (compact) {
    return (
      <span
        className="text-xs"
        data-testid="definition-origin"
        style={{ color: "var(--color-text-muted)" }}
        title={origin.files.map((f) => `${f.path} sha256 ${f.sha256}`).join("\n")}
      >
        {summary}
      </span>
    );
  }
  return (
    <div
      className="flex flex-col gap-1 text-xs"
      data-testid="definition-origin"
      style={{ color: "var(--color-text-secondary)" }}
    >
      <span>
        {summary}{" "}
        <span title={new Date(origin.imported_at).toLocaleString()}>
          ({relativeTime(origin.imported_at)})
        </span>
      </span>
      <ul className="flex flex-col gap-0.5 font-mono" style={{ color: "var(--color-text-muted)" }}>
        {origin.files.map((f) => (
          <li key={f.path} title={f.sha256}>
            {f.path} {fileSizeLabel(f.size)} sha256 {shortHash(f.sha256)}
          </li>
        ))}
      </ul>
    </div>
  );
}
