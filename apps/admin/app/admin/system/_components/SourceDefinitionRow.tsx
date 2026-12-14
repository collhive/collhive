"use client";

import type { SourceDefinition } from "@collhive/types";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Btn } from "@/app/admin/_components/Btn";
import { Pill } from "@/app/admin/_components/Pill";
import {
  INCOMPATIBLE_VERSION_REASON,
  newestRunnableVersion,
  startBlockedReason,
  startFromDefinitionRoute,
} from "@/lib/definitionSources";
import { importedRecordRoute } from "@/lib/definitions";

/**
 * One definition of a source: its name, kind, id, newest runnable version, summary,
 * every version offered (one this CollHive cannot run is muted, the reason on hover), the records
 * imported from it, and "Start from this definition", which opens the Environments or Services
 * page with its Start from a definition panel on this definition.
 */
export function SourceDefinitionRow({
  sourceId,
  sourceEnabled,
  definition,
}: {
  sourceId: string;
  sourceEnabled: boolean;
  definition: SourceDefinition;
}) {
  const router = useRouter();
  const newest = newestRunnableVersion(definition);
  const blocked = startBlockedReason(sourceEnabled, definition);
  return (
    <li
      data-testid={`source-definition-${definition.kind}-${definition.id}`}
      className="flex flex-col gap-2 py-3"
      style={{ borderBottom: "1px solid var(--color-border-dark)" }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
          {definition.name}
        </span>
        <Pill variant="muted">{definition.kind === "service" ? "Service" : "Workspace"}</Pill>
        <span className="font-mono text-xs" style={{ color: "var(--color-text-muted)" }}>
          {definition.id}
        </span>
        <span className="font-mono text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {newest ?? "no version this CollHive can run"}
        </span>
      </div>
      {definition.summary && (
        <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          {definition.summary}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span style={{ color: "var(--color-text-muted)" }}>Versions</span>
        {definition.versions.map((v) => (
          <span
            key={v.version}
            className="font-mono"
            data-testid={`version-${definition.kind}-${definition.id}-${v.version}`}
            title={v.compatible ? undefined : INCOMPATIBLE_VERSION_REASON}
            style={{
              color: v.compatible ? "var(--color-text-primary)" : "var(--color-text-muted)",
              opacity: v.compatible ? 1 : 0.6,
            }}
          >
            {v.version}
          </span>
        ))}
      </div>
      {definition.imported_as.map((record) => (
        <div
          key={record.server_id}
          className="flex flex-wrap items-center gap-2 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          <span>
            Imported as{" "}
            <Link
              href={importedRecordRoute(definition.kind, record.server_id)}
              className="underline"
              style={{ color: "var(--color-accent-text)" }}
            >
              {record.display_name}
            </Link>{" "}
            ({record.version})
          </span>
          {record.update_available && (
            <Pill variant="warn">Update available: {record.update_available}</Pill>
          )}
        </div>
      ))}
      <div className="flex flex-wrap items-center gap-2">
        <Btn
          variant="ghost"
          size="sm"
          disabled={blocked !== null}
          data-agent-id={`btn-start-from-source-definition-${definition.kind}-${definition.id}`}
          onClick={() => router.push(startFromDefinitionRoute(sourceId, definition))}
        >
          Start from this definition
        </Btn>
        {blocked && (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {blocked}
          </span>
        )}
      </div>
    </li>
  );
}
