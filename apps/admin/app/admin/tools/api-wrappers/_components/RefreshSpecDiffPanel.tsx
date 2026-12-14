"use client";

import type { RefreshSpecDiff, WrapperOperation, WrapperResponse } from "@collhive/types";
import { Loader2, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { OperationsList } from "./OperationsList";

/**
 * `RefreshSpecDiffModal`'s replacement — the SAME body
 * (fetch a diff, preview added/removed/changed operations, Apply/Cancel),
 * now plain content for the "Refresh spec" `InlinePanel` under a
 * wrapper-kind row on `/admin/tools/mcp-servers` (the caller supplies the
 * panel's own header/title/Close).
 */
export function RefreshSpecDiffPanel({
  wrapper,
  onApplied,
  onCancel,
}: {
  wrapper: WrapperResponse;
  onApplied: (updated: WrapperResponse) => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [loading, setLoading] = useState(false);
  const [diff, setDiff] = useState<RefreshSpecDiff | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [applying, setApplying] = useState(false);

  async function fetchDiff() {
    setLoading(true);
    setErr(null);
    try {
      const result = await client.admin.refreshSpec(wrapper.id);
      setDiff(result);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to fetch diff");
    } finally {
      setLoading(false);
    }
  }

  async function applyDiff() {
    if (!diff) return;
    setApplying(true);
    setErr(null);
    try {
      const currentByName: Record<string, WrapperOperation> = {};
      for (const op of wrapper.operations) currentByName[op.name] = op;

      const removedNames = new Set(diff.removed.map((op) => op.name));
      const changedByName: Record<string, WrapperOperation> = {};
      for (const c of diff.changed) changedByName[c.name] = c.new;

      const surviving = wrapper.operations
        .filter((op) => !removedNames.has(op.name))
        .map((op) => changedByName[op.name] ?? op);

      const merged = [...surviving, ...diff.added];
      const updated = await client.admin.patchWrapper(wrapper.id, { operations: merged });
      onApplied(updated);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Apply failed");
    } finally {
      setApplying(false);
    }
  }

  const totalChanges = diff ? diff.added.length + diff.removed.length + diff.changed.length : 0;

  return (
    <div className="flex flex-col gap-4">
      {!diff && (
        <div className="flex flex-col items-center gap-3 py-4">
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Re-fetch the spec from{" "}
            <code style={{ color: "var(--color-text-secondary)" }}>
              {String(wrapper.base_config.spec_url ?? "(no spec_url)")}
            </code>{" "}
            and preview what changed.
          </p>
          <Btn onClick={fetchDiff} disabled={loading}>
            {loading ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
            {loading ? "Fetching…" : "Check for changes"}
          </Btn>
        </div>
      )}

      {err && !diff && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {err}
        </p>
      )}

      {diff && (
        <div className="flex flex-col gap-4">
          {totalChanges === 0 && (
            <p className="text-xs" style={{ color: "var(--color-ok)" }}>
              No changes — spec is up to date.
            </p>
          )}

          {diff.added.length > 0 && (
            <section className="flex flex-col gap-2">
              <h3 className="text-xs font-semibold" style={{ color: "var(--color-ok)" }}>
                + {diff.added.length} new operation{diff.added.length !== 1 ? "s" : ""}
              </h3>
              <OperationsList operations={diff.added} />
            </section>
          )}

          {diff.removed.length > 0 && (
            <section className="flex flex-col gap-2">
              <h3 className="text-xs font-semibold" style={{ color: "var(--color-error)" }}>
                − {diff.removed.length} removed operation{diff.removed.length !== 1 ? "s" : ""}
              </h3>
              <OperationsList operations={diff.removed} />
            </section>
          )}

          {diff.changed.length > 0 && (
            <section className="flex flex-col gap-2">
              <h3 className="text-xs font-semibold" style={{ color: "var(--color-attention)" }}>
                ~ {diff.changed.length} changed operation{diff.changed.length !== 1 ? "s" : ""}
              </h3>
              <OperationsList operations={diff.changed.map((c) => c.new)} />
            </section>
          )}
        </div>
      )}

      {diff && totalChanges > 0 && (
        <div
          className="flex gap-2 border-t pt-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          {err && (
            <p className="flex-1 text-xs" style={{ color: "var(--color-error)" }}>
              {err}
            </p>
          )}
          {/* NOT disabled={busy} —
              RefreshSpecDiffModal's own busyBlocksClose={false} existed because the spec re-fetch goes to a
              customer-supplied URL and can hang, so dismissal must stay
              live throughout. The panel's header Close and Escape already
              stay live; this footer Cancel is the third dismissal path
              and must match them, not the Apply button's own disabled
              (which SHOULD gate on `applying` — a second click mid-apply
              is the thing to prevent). */}
          <Btn variant="ghost" size="sm" onClick={onCancel}>
            Cancel
          </Btn>
          <Btn variant="primary" size="sm" onClick={applyDiff} disabled={applying}>
            {applying ? <Loader2 size={13} className="animate-spin" /> : null}
            {applying ? "Applying…" : "Apply changes"}
          </Btn>
        </div>
      )}
    </div>
  );
}
