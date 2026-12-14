"use client";

import type { ModelChainResponse, ModelChainUsage } from "@collhive/types";
import { AlertTriangle, Link2, Pencil, Trash2 } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { usageLabel } from "./chainErrors";

const REASON_TEXT: Record<string, string> = {
  model_disabled: "model disabled — skipped",
  provider_disabled: "provider disabled — skipped",
};

/**
 * One chain on the Chains tab: its name, its members
 * in the order they are tried, Edit and Delete. A member whose model or
 * provider is disabled is flagged (it stays in the chain and is skipped at
 * runtime); a chain left with no members (its models were
 * deleted) says it adds nothing. A refused delete lists, inline here, every
 * setting that still uses the chain.
 */
export function ChainCard({
  chain,
  refusal,
  onEdit,
  onDelete,
  onDismissRefusal,
  editing,
  children,
}: {
  chain: ModelChainResponse;
  /** The usages of a refused delete, shown until dismissed. */
  refusal: ModelChainUsage[] | null;
  onEdit: () => void;
  onDelete: () => void;
  onDismissRefusal: () => void;
  /** True while this chain's editor is open (in `children`). */
  editing: boolean;
  /** The inline editor, rendered under the header while editing. */
  children?: React.ReactNode;
}) {
  const unusable = chain.members.filter((m) => !m.usable).length;
  return (
    <section
      aria-label={`Chain ${chain.name}`}
      data-agent-id={chain.id}
      tabIndex={-1}
      className="border p-5"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <div className="mb-3 flex items-start justify-between gap-4">
        <div className="flex items-center gap-2">
          <Link2 size={14} style={{ color: "var(--color-accent-text)" }} />
          <h2 className="text-sm font-semibold text-[var(--color-text-primary)]">{chain.name}</h2>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {chain.members.length} model{chain.members.length === 1 ? "" : "s"}
            {unusable > 0 ? ` · ${unusable} skipped` : ""}
          </span>
        </div>
        {!editing && (
          <div className="flex gap-2">
            <Btn
              variant="ghost"
              size="sm"
              icon={<Pencil size={12} />}
              onClick={onEdit}
              aria-label={`Edit ${chain.name}`}
              id={`chain-edit-${chain.id}`}
            >
              Edit
            </Btn>
            <Btn
              variant="danger"
              size="sm"
              icon={<Trash2 size={12} />}
              onClick={onDelete}
              aria-label={`Delete ${chain.name}`}
              id={`chain-delete-${chain.id}`}
            >
              Delete
            </Btn>
          </div>
        )}
      </div>

      {refusal && (
        <div
          role="alert"
          className="mb-3 border px-3 py-2 text-xs"
          style={{
            borderColor: "color-mix(in srgb, var(--color-error) 40%, transparent)",
            color: "var(--color-text-primary)",
          }}
        >
          <p className="mb-1 font-semibold" style={{ color: "var(--color-error)" }}>
            Can’t delete — this chain is still used by:
          </p>
          <ul className="list-disc pl-5">
            {refusal.map((u) => (
              <li key={`${u.kind}-${u.id ?? u.name}`}>{usageLabel(u)}</li>
            ))}
          </ul>
          <p className="mt-1" style={{ color: "var(--color-text-muted)" }}>
            Remove it from those settings first.{" "}
            <button
              type="button"
              onClick={onDismissRefusal}
              className="underline"
              style={{ color: "var(--color-text-secondary)" }}
            >
              Dismiss
            </button>
          </p>
        </div>
      )}

      {editing ? (
        children
      ) : chain.members.length === 0 ? (
        <p className="flex items-center gap-1.5 text-xs" style={{ color: "var(--color-warning)" }}>
          <AlertTriangle size={12} /> No models — its models were deleted, so this chain adds
          nothing. Edit it to add one.
        </p>
      ) : (
        <ol className="flex flex-col gap-1" aria-label={`${chain.name} models`}>
          {chain.members.map((m) => (
            <li key={m.model_id} className="flex items-center gap-2 text-sm">
              <span
                className="w-5 font-mono text-xs"
                style={{ color: "var(--color-text-muted)" }}
                aria-hidden="true"
              >
                {m.position + 1}
              </span>
              <span
                style={{
                  color: m.usable ? "var(--color-text-primary)" : "var(--color-text-muted)",
                }}
              >
                {m.provider_name} / {m.display_name}
              </span>
              {!m.usable && m.unusable_reason && (
                <span
                  className="flex items-center gap-1 border px-1.5 py-0.5 text-[11px]"
                  data-testid={`member-flag-${m.model_id}`}
                  style={{
                    borderColor: "color-mix(in srgb, var(--color-warning) 50%, transparent)",
                    color: "var(--color-warning)",
                  }}
                >
                  <AlertTriangle size={11} /> {REASON_TEXT[m.unusable_reason]}
                </span>
              )}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
