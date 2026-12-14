"use client";

import type { DefinitionSourceResponse, SourceDefinitionsResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { useClient } from "@/lib/client";
import { definitionErrorText } from "@/lib/definitions";
import { SourceDefinitionRow } from "./SourceDefinitionRow";

/**
 * The Definitions panel of a source: what it offered at its last Refresh. Opening it
 * fetches nothing from the source (it reads the cached copy); only Refresh does, and the panel
 * reloads when the source's `fetched_at` changes.
 */
export function SourceDefinitionsPanel({
  source,
  busy,
  onRefresh,
  onClose,
}: {
  source: DefinitionSourceResponse;
  busy: boolean;
  onRefresh: () => void;
  onClose: () => void;
}) {
  const client = useClient();
  const [data, setData] = useState<SourceDefinitionsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { fetched_at: fetchedAt, enabled, fetch_error: fetchError } = source;
  const sourceId = source.id;
  // A Refresh (fetched_at, fetch_error) or an Enable / Disable (enabled) changes the row, so read again.
  // biome-ignore lint/correctness/useExhaustiveDependencies: those row fields only trigger the read.
  useEffect(() => {
    let live = true;
    setError(null);
    client.admin
      .getSourceDefinitions(sourceId)
      .then((read) => live && setData(read))
      .catch(
        (e) => live && setError(definitionErrorText(e, "The definitions could not be loaded."))
      );
    return () => {
      live = false;
    };
  }, [client, sourceId, fetchedAt, enabled, fetchError]);

  const muted = { color: "var(--color-text-muted)" };
  return (
    <InlinePanel
      title={`Definitions in ${source.display_name}`}
      onClose={onClose}
      contentReady={data !== null || error !== null}
    >
      <div className="flex flex-col gap-3" data-testid={`source-definitions-${source.id}`}>
        {data?.fetched_at && (
          <span
            className="text-xs"
            style={muted}
            title={new Date(data.fetched_at).toLocaleString()}
          >
            As of {relativeTime(data.fetched_at)}
          </span>
        )}
        {data && !data.enabled && (
          <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
            This source is disabled: its definitions are listed but not offered in Start from a
            definition.
          </p>
        )}
        {(data?.fetch_error ?? error) && (
          <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
            {data?.fetch_error ?? error}
          </p>
        )}
        {data && !data.fetched_at && (
          <div className="flex items-center gap-3 text-[13px]" style={muted}>
            <span>This source has not been fetched yet.</span>
            <Btn variant="ghost" size="sm" disabled={busy} onClick={onRefresh}>
              {busy ? "Working..." : "Refresh"}
            </Btn>
          </div>
        )}
        {data?.fetched_at && data.definitions.length === 0 && (
          <p className="text-[13px]" style={muted}>
            This source offers no definitions.
          </p>
        )}
        <ul className="flex flex-col">
          {(data?.definitions ?? []).map((definition) => (
            <SourceDefinitionRow
              key={`${definition.kind}/${definition.id}`}
              sourceId={source.id}
              sourceEnabled={data?.enabled ?? false}
              definition={definition}
            />
          ))}
        </ul>
      </div>
    </InlinePanel>
  );
}
