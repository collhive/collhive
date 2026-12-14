"use client";

import type {
  ModelRefreshOutcome,
  ModelRefreshPreview,
  ModelRefreshResult,
  RefreshFieldDiff,
} from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { useClient } from "@/lib/client";
import { ModelRefreshEntryStatus } from "./ModelRefreshEntryStatus";

type FieldName = RefreshFieldDiff["field"];

const FIELD_LABELS: Record<FieldName, string> = {
  context_window: "Context window",
  max_output_tokens: "Max output tokens",
  cost_per_1k_input_tokens: "Cost / 1k input ($)",
  cost_per_1k_output_tokens: "Cost / 1k output ($)",
};

function showValue(v: string | number | null): string {
  return v === null || v === "" ? "—" : String(v);
}

function tickKey(modelId: string, field: FieldName): string {
  return `${modelId}:${field}`;
}

/** Every field the PROVIDER reported starts ticked (the admin unticks what to
 * keep). A value that only comes from CollHive's known-models table starts
 * unticked: the provider said nothing, so the admin opts in. */
function initiallyTicked(preview: ModelRefreshPreview): Set<string> {
  const ticked = new Set<string>();
  for (const m of preview.models)
    for (const f of m.fields ?? [])
      if (f.source === "provider") ticked.add(tickKey(m.model_id, f.field));
  return ticked;
}

function outcomeText(o: ModelRefreshOutcome): string {
  if (o.status === "applied") {
    const done = `Updated: ${(o.applied_fields ?? []).map((f) => FIELD_LABELS[f]).join(", ")}.`;
    return o.message ? `${done} ${o.message}` : done;
  }
  return o.message ?? (o.status === "refused" ? "Refused." : "Unchanged.");
}

/**
 * "Refresh from provider" / "Refresh all models". An inline
 * panel (no dialog): it fetches the diff — field, current value, provider
 * value — and writes nothing until Apply. Every field the provider reported starts ticked, a known-table value unticked;
 * unticked fields are left alone. A field the provider does not report is
 * never offered as a change to empty; a model it no longer lists is shown as
 * "not found at the provider" and left unchanged.
 *
 * `modelIds` null refreshes every model of the provider (one list fetch).
 */
export function ModelRefreshPanel({
  providerId,
  modelIds,
  title,
  onClose,
  onApplied,
  embedded = false,
  applyDisabledReason,
}: {
  providerId: string;
  modelIds: string[] | null;
  title: string;
  onClose: () => void;
  /** Called after a successful apply, so the page reloads its model list. */
  onApplied: (result: ModelRefreshResult) => void;
  /** Shown inside a model's edit band: Tab flows on to the band. */
  embedded?: boolean;
  /** Why Apply is disabled (the band has unsaved edits an apply would replace), or undefined. */
  applyDisabledReason?: string;
}) {
  const client = useClient();
  const [preview, setPreview] = useState<ModelRefreshPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [applying, setApplying] = useState(false);
  const [result, setResult] = useState<ModelRefreshResult | null>(null);

  const load = useCallback(async () => {
    setPreview(null);
    setError(null);
    try {
      const p = await client.admin.previewModelRefresh(providerId, modelIds ?? undefined);
      setPreview(p);
      setTicked(initiallyTicked(p));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not read the provider's model list.");
    }
  }, [client, providerId, modelIds]);

  useEffect(() => {
    void load();
  }, [load]);

  function toggle(key: string) {
    setTicked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  async function apply() {
    if (!preview) return;
    const models = preview.models
      .map((m) => ({
        model_id: m.model_id,
        // The previewed provider value rides along: the server writes a field
        // only if the provider still reports that same value.
        fields: (m.fields ?? [])
          .filter((f) => ticked.has(tickKey(m.model_id, f.field)))
          .map((f) => ({ field: f.field, value: f.provider })),
      }))
      .filter((m) => (m.fields ?? []).length > 0);
    setApplying(true);
    setError(null);
    try {
      const r = await client.admin.applyModelRefresh(providerId, models);
      setResult(r);
      onApplied(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not apply the refresh.");
    } finally {
      setApplying(false);
    }
  }

  const tickedCount = ticked.size;
  const nothingToChange = preview?.models.every((m) => (m.fields ?? []).length === 0);

  return (
    <InlinePanel
      title={title}
      onClose={onClose}
      contentReady={preview !== null || error !== null}
      embedded={embedded}
    >
      <div data-agent-id="model-refresh-panel" className="flex flex-col gap-3 text-xs">
        {preview === null && error === null && (
          <p className="flex items-center gap-2" style={{ color: "var(--color-text-muted)" }}>
            <Loader2 size={12} className="animate-spin" /> Reading what the provider reports…
          </p>
        )}
        {error && (
          <div className="flex items-center gap-3">
            <p role="alert" style={{ color: "var(--color-error)" }}>
              {error}
            </p>
            {preview === null && (
              <Btn size="sm" variant="secondary" onClick={() => void load()}>
                Retry
              </Btn>
            )}
          </div>
        )}

        {preview?.models.length === 0 && (
          <p style={{ color: "var(--color-text-muted)" }}>This provider has no saved models.</p>
        )}

        {result === null &&
          preview?.models.map((m) => (
            <div key={m.model_id} className="flex flex-col gap-1">
              <p className="font-mono" style={{ color: "var(--color-text-primary)" }}>
                {m.model_identifier}
                {m.display_name !== m.model_identifier && (
                  <span style={{ color: "var(--color-text-muted)" }}> · {m.display_name}</span>
                )}
              </p>
              <ModelRefreshEntryStatus entry={m} />
              {(m.fields ?? []).length > 0 && (
                <table className="w-full max-w-[640px] text-left">
                  <thead>
                    <tr style={{ color: "var(--color-text-muted)" }}>
                      <th className="w-8 py-1 font-semibold">
                        <span className="sr-only">Apply</span>
                      </th>
                      <th className="py-1 font-semibold">Field</th>
                      <th className="py-1 font-semibold">Current</th>
                      <th className="py-1 font-semibold">Provider</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(m.fields ?? []).map((f) => {
                      const key = tickKey(m.model_id, f.field);
                      const id = `refresh-${key}`;
                      return (
                        <tr key={key} style={{ color: "var(--color-text-primary)" }}>
                          <td className="py-1">
                            <input
                              id={id}
                              type="checkbox"
                              checked={ticked.has(key)}
                              onChange={() => toggle(key)}
                              aria-label={`Apply ${FIELD_LABELS[f.field]} to ${m.model_identifier}`}
                              className="h-3.5 w-3.5"
                              style={{ accentColor: "var(--color-warm-authority)" }}
                            />
                          </td>
                          <td className="py-1">
                            <label htmlFor={id}>{FIELD_LABELS[f.field]}</label>
                          </td>
                          <td
                            className="py-1 font-mono"
                            style={{ color: "var(--color-text-secondary)" }}
                          >
                            {showValue(f.current)}
                          </td>
                          <td className="py-1 font-mono">
                            {showValue(f.provider)}
                            {f.source === "known_models" && (
                              <span
                                className="ml-2 font-sans"
                                style={{ color: "var(--color-text-muted)" }}
                              >
                                known value
                              </span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          ))}

        {result?.models.map((o) => (
          <p key={o.model_id} style={{ color: "var(--color-text-primary)" }}>
            <span className="font-mono">{o.model_identifier}</span>
            <span
              style={{
                color:
                  o.status === "refused" ? "var(--color-error)" : "var(--color-text-secondary)",
              }}
            >
              {" "}
              — {outcomeText(o)}
            </span>
          </p>
        ))}
        {result && result.models.length === 0 && (
          <p style={{ color: "var(--color-text-muted)" }}>Nothing was selected.</p>
        )}

        {result === null && preview !== null && (
          <div className="flex items-center gap-3">
            <Btn
              size="sm"
              data-agent-id="btn-apply-model-refresh"
              onClick={apply}
              disabled={applying || tickedCount === 0 || applyDisabledReason !== undefined}
              aria-describedby={applyDisabledReason ? "apply-refresh-reason" : undefined}
              icon={applying ? <Loader2 size={12} className="animate-spin" /> : undefined}
            >
              {tickedCount === 0
                ? "Apply"
                : `Apply ${tickedCount} change${tickedCount === 1 ? "" : "s"}`}
            </Btn>
            {applyDisabledReason && (
              <span id="apply-refresh-reason" style={{ color: "var(--color-text-muted)" }}>
                {applyDisabledReason}
              </span>
            )}
            {nothingToChange && (
              <span style={{ color: "var(--color-text-muted)" }}>
                Nothing to change: the saved values match what the provider reports.
              </span>
            )}
          </div>
        )}
      </div>
    </InlinePanel>
  );
}
