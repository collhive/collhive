"use client";

import type { CatalogEntry, CatalogResponse } from "@collhive/types";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Pill } from "@/app/admin/_components/Pill";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { CatalogEntryUse } from "./CatalogEntryUse";

/**
 * Start from a definition, on the Environments and Services pages: the
 * catalogue the enabled sources offer for this page's kind. Opening it fetches any source not
 * fetched in the last 15 minutes; Refresh fetches all. Each entry shows its name, summary, the
 * latest version this CollHive can run, its source and "Imported as ..." when a record already
 * came from it. With no sources it points to System -> Definition sources.
 */
export function StartFromDefinitionPanel({
  kind,
  initialPick = null,
  onClose,
  onUsed,
}: {
  kind: "workspace" | "service";
  /** Open on this definition (from a source's Definitions panel). */
  initialPick?: { sourceId: string; definitionId: string } | null;
  onClose: () => void;
  onUsed: (route: string) => void;
}) {
  const client = useClient();
  const [catalog, setCatalog] = useState<CatalogResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const pickedKey = initialPick ? `${initialPick.sourceId}/${initialPick.definitionId}` : null;
  const [open, setOpen] = useState<string | null>(pickedKey);

  const load = useCallback(
    async (refresh: boolean) => {
      setLoading(true);
      setError(null);
      try {
        setCatalog(await client.admin.getDefinitionCatalog({ kind, refresh }));
      } catch (e) {
        setError(definitionErrorText(e, "The catalogue could not be loaded."));
      } finally {
        setLoading(false);
      }
    },
    [client, kind]
  );

  useEffect(() => {
    void load(false);
  }, [load]);

  const noun = kind === "service" ? "service" : "workspace";
  const key = (e: CatalogEntry) => `${e.source_id}/${e.id}`;
  return (
    <InlinePanel title="Start from a definition" onClose={onClose} contentReady={!loading}>
      <div className="flex flex-col gap-4" data-testid="start-from-definition-panel">
        <div className="flex items-center gap-3">
          <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
            Ready-made {noun} definitions from your definition sources. Nothing is created until you
            press Use this definition, and the {noun} starts disabled.
          </p>
          <span className="ml-auto">
            <Btn variant="ghost" size="sm" disabled={loading} onClick={() => void load(true)}>
              Refresh
            </Btn>
          </span>
        </div>

        {loading && (
          <p role="status" className="text-sm" style={{ color: "var(--color-text-muted)" }}>
            Loading the catalogue...
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}

        {catalog && catalog.sources.length === 0 && (
          <p className="text-[13px]" data-testid="no-sources">
            No definition sources are enabled.{" "}
            <Link
              href="/admin/system"
              className="underline"
              style={{ color: "var(--color-accent-text)" }}
            >
              Add one under System, Definition sources
            </Link>
            .
          </p>
        )}
        {catalog?.sources
          .filter((s) => s.fetch_error)
          .map((s) => (
            <p key={s.id} role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
              {s.display_name}: {s.fetch_error}
            </p>
          ))}
        {catalog && catalog.sources.length > 0 && catalog.entries.length === 0 && !loading && (
          <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
            The sources offer no {noun} definitions.
          </p>
        )}
        {catalog && !loading && pickedKey && !catalog.entries.some((e) => key(e) === pickedKey) && (
          <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
            That definition is not on offer here (its source may be disabled).
          </p>
        )}
        {catalog && catalog.unavailable_count > 0 && (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {catalog.unavailable_count}{" "}
            {catalog.unavailable_count === 1 ? "version needs" : "versions need"} a newer CollHive
            and {catalog.unavailable_count === 1 ? "is" : "are"} not offered.
          </p>
        )}

        <ul className="flex flex-col">
          {(catalog?.entries ?? []).map((entry) => (
            <li
              key={key(entry)}
              data-testid={`catalog-entry-${entry.id}`}
              className="flex flex-col gap-2 py-3"
              style={{ borderBottom: "1px solid var(--color-border-dark)" }}
            >
              <div className="flex flex-wrap items-center gap-2">
                <span
                  className="text-sm font-semibold"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {entry.name}
                </span>
                <span
                  className="font-mono text-xs"
                  style={{ color: "var(--color-text-secondary)" }}
                >
                  {entry.latest_version ?? "no version this CollHive can run"}
                </span>
                <Pill variant="muted">{entry.source_name}</Pill>
              </div>
              {entry.summary && (
                <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
                  {entry.summary}
                </p>
              )}
              {entry.imported_as.map((record) => (
                <span
                  key={record.server_id}
                  className="text-xs"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Imported as {record.display_name} ({record.version})
                  {record.update_available ? `, update available: ${record.update_available}` : ""}
                </span>
              ))}
              {entry.latest_version &&
                (open === key(entry) ? (
                  <CatalogEntryUse entry={entry} onUsed={onUsed} />
                ) : (
                  <div>
                    <Btn variant="ghost" size="sm" onClick={() => setOpen(key(entry))}>
                      Choose
                    </Btn>
                  </div>
                ))}
            </li>
          ))}
        </ul>
      </div>
    </InlinePanel>
  );
}
