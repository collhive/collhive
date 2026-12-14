"use client";

import type { ModelListEntry } from "@collhive/types";
import { AlertTriangle } from "lucide-react";
import { useRef } from "react";
import { type ChainOption, useAllChains } from "@/hooks/useAllChains";
import { type ModelOption, useAllModels } from "@/hooks/useAllModels";
import { completeEntries, isBlankEntry, LONG_MODEL_LIST_AT } from "@/lib/modelList";
import { ChainSelect } from "./ChainSelect";
import { ModelSelect } from "./ModelSelect";
import { OrderedListEditor } from "./OrderedListEditor";
import { SegmentedControl } from "./SegmentedControl";

type EntryKind = "model" | "chain";

const KIND_OPTIONS = [
  { value: "model", label: "Model" },
  { value: "chain", label: "Chain" },
] as const satisfies readonly { value: EntryKind; label: string }[];

const kindOf = (entry: ModelListEntry): EntryKind => ("model_id" in entry ? "model" : "chain");

/** What is wrong with one row, if anything: `error` rows are refused by the
 * server, `warning` rows are saved but skipped at runtime (or not saved
 * at all, for a blank row). */
function entryFlag(
  entry: ModelListEntry,
  models: readonly ModelOption[],
  chains: readonly ChainOption[],
  repeated: boolean
): { tone: "error" | "warning"; text: string } | null {
  if (isBlankEntry(entry)) {
    return {
      tone: "warning",
      text: `Choose a ${kindOf(entry)} — an empty row is not saved.`,
    };
  }
  if (repeated) return { tone: "error", text: "Listed twice — keep it once." };
  if ("model_id" in entry) {
    const model = models.find((m) => m.id === entry.model_id);
    if (model && !model.enabled) {
      return { tone: "warning", text: "Model disabled — skipped at runtime." };
    }
    if (model && !model.providerEnabled) {
      return { tone: "warning", text: "Provider disabled — skipped at runtime." };
    }
    return null;
  }
  const chain = chains.find((c) => c.id === entry.chain_id);
  if (!chain) return null;
  if (chain.memberCount === 0) {
    return { tone: "warning", text: "Empty chain — it adds no models." };
  }
  if (chain.unusableCount === chain.memberCount) {
    return {
      tone: "warning",
      text: "Every model in this chain is disabled (or its provider is) — skipped at runtime.",
    };
  }
  if (chain.unusableCount > 0) {
    return {
      tone: "warning",
      text: `${chain.unusableCount} of ${chain.memberCount} models in this chain skipped at runtime (disabled model or provider).`,
    };
  }
  return null;
}

/**
 * ModelListEditor — the ONE ordered model list of a model setting (the list editor that replaced the primary picker plus
 * `BackupListEditor`): every entry is a single model or a named chain
 * (Admin → Providers → Chains). **The first entry is the first choice**
 * (captioned "First choice"); the rest are "Then" — tried in order when the
 * ones before them fail. A chain in any position stands for its models in
 * order, so a chain as the first choice means its models first, then the
 * rest of the list. Used only through `ModelSetting` — no page renders its
 * own list.
 *
 * - **Controlled**, on the shared `OrderedListEditor` (add, remove, move
 *   up/down with real buttons; focus follows the item; moves and removals
 *   are announced). `entries` in, the whole new list out via `onChange`.
 * - **Each row: a caption, a kind toggle, then the matching picker** — a
 *   `SegmentedControl` (Model / Chain, "Entry N kind") and the shared
 *   `ModelSelect` ("Entry N model") or `ChainSelect` ("Entry N chain").
 *   Switching the kind empties the row. A picker never offers what the list
 *   already holds.
 * - **A new row starts blank** (`{model_id: ""}`) and says so; the caller
 *   saves `completeEntries(entries)`, so a blank row is never sent.
 * - **Flags**, under the row: an entry listed twice (refused by the
 *   server), a disabled model or provider, an empty chain or one with
 *   skipped members (saved, but skipped at runtime).
 *   The chain flags come from the chain list's `usable` flags.
 * - **The long-list hint** — no cap, just a note once the list
 *   expands to `LONG_MODEL_LIST_AT` distinct models or more (a chain counts
 *   its members, a model listed twice once): every model gets a try and a
 *   retry, so a full outage could take a while.
 * - **Accessible flags:** a row's flag has an id that the row's kind toggle
 *   and picker name in `aria-describedby`, so a screen reader reads it with
 *   the control; the row's caption is named the same way.
 *
 * Row keys must survive a reorder and a value change, and an entry is a
 * bare `{model_id}` / `{chain_id}` (two blank rows look identical), so a
 * key is kept per entry object and carried over when a row's entry is
 * replaced.
 */
export function ModelListEditor({
  id,
  label,
  entries,
  onChange,
  emptyMessage = "No models — the setting is not set.",
  disabled = false,
}: {
  /** Prefix for the row controls' ids — unique on the page. */
  id: string;
  /** The list's accessible name, e.g. "Supervisor Model list". */
  label: string;
  entries: readonly ModelListEntry[];
  onChange: (entries: ModelListEntry[]) => void;
  /** Shown instead of the list when it is empty — what an empty list means
   * for THIS setting (unset; the persona's models; …). */
  emptyMessage?: string;
  disabled?: boolean;
}) {
  const { options: models } = useAllModels();
  const { options: chains } = useAllChains();

  const keys = useRef(new WeakMap<ModelListEntry, string>());
  const counter = useRef(0);
  const keyOf = (entry: ModelListEntry) => {
    let key = keys.current.get(entry);
    if (!key) {
      counter.current += 1;
      key = `${id}-entry-${counter.current}`;
      keys.current.set(entry, key);
    }
    return key;
  };

  function replace(index: number, next: ModelListEntry) {
    keys.current.set(next, keyOf(entries[index]));
    onChange(entries.map((e, i) => (i === index ? next : e)));
  }

  const usedModels = (except: number) =>
    entries.flatMap((e, i) => (i !== except && "model_id" in e && e.model_id ? [e.model_id] : []));
  const usedChains = (except: number) =>
    entries.flatMap((e, i) => (i !== except && "chain_id" in e && e.chain_id ? [e.chain_id] : []));

  const nameOf = (entry: ModelListEntry, index: number) => {
    if ("model_id" in entry) {
      return models.find((m) => m.id === entry.model_id)?.label ?? `entry ${index + 1}`;
    }
    return chains.find((c) => c.id === entry.chain_id)?.label ?? `entry ${index + 1}`;
  };

  // The models the list expands to, each once — as the engine walks it (a
  // chain not loaded yet counts as one).
  const attempts = new Set(
    completeEntries(entries).flatMap((e) =>
      "model_id" in e
        ? [e.model_id]
        : (chains.find((c) => c.id === e.chain_id)?.memberIds ?? [`chain:${e.chain_id}`])
    )
  );
  const seen = (entry: ModelListEntry, index: number) =>
    entries.findIndex((e) => JSON.stringify(e) === JSON.stringify(entry)) !== index;
  const flagOf = (entry: ModelListEntry, index: number) =>
    entryFlag(entry, models, chains, seen(entry, index));
  // The row flag's / caption's id — what the row's controls name in
  // `aria-describedby`.
  const flagId = (entry: ModelListEntry) => `${keyOf(entry)}-flag`;
  const captionId = (entry: ModelListEntry) => `${keyOf(entry)}-caption`;

  return (
    <div className="flex flex-col gap-2">
      <OrderedListEditor
        aria-label={label}
        items={entries}
        onChange={onChange}
        getKey={keyOf}
        itemLabel={nameOf}
        createItem={() => ({ model_id: "" })}
        addLabel="Add model or chain"
        emptyMessage={emptyMessage}
        disabled={disabled}
        renderItem={(entry, index) => {
          const kind = kindOf(entry);
          const rowId = `${keyOf(entry)}-${kind}`;
          const describedBy =
            [captionId(entry), flagOf(entry, index) ? flagId(entry) : null]
              .filter(Boolean)
              .join(" ") || undefined;
          return (
            <div className="flex flex-col gap-1">
              <p
                id={captionId(entry)}
                data-testid={`${id}-entry-caption-${index}`}
                className="text-[11px] font-semibold uppercase tracking-wider"
                style={{
                  color: index === 0 ? "var(--color-accent-text)" : "var(--color-text-muted)",
                }}
              >
                {index === 0 ? "First choice" : "Then"}
              </p>
              <div className="flex flex-wrap items-end gap-2">
                <SegmentedControl
                  aria-label={`Entry ${index + 1} kind`}
                  aria-describedby={describedBy}
                  options={KIND_OPTIONS}
                  value={kind}
                  onChange={(next) => {
                    if (next !== kind) {
                      replace(index, next === "model" ? { model_id: "" } : { chain_id: "" });
                    }
                  }}
                />
                <div className="min-w-[12rem] flex-1">
                  {"model_id" in entry ? (
                    <ModelSelect
                      id={rowId}
                      label={`Entry ${index + 1} model`}
                      value={entry.model_id}
                      onChange={(modelId) => replace(index, { model_id: modelId })}
                      excludeIds={usedModels(index)}
                      describedBy={describedBy}
                    />
                  ) : (
                    <ChainSelect
                      id={rowId}
                      label={`Entry ${index + 1} chain`}
                      value={entry.chain_id}
                      onChange={(chainId) => replace(index, { chain_id: chainId })}
                      excludeIds={usedChains(index)}
                      describedBy={describedBy}
                    />
                  )}
                </div>
              </div>
            </div>
          );
        }}
        renderDetail={(entry, index) => {
          const flag = flagOf(entry, index);
          if (!flag) return null;
          return (
            <p
              id={flagId(entry)}
              className="flex items-center gap-1.5 text-xs"
              data-testid={`${id}-entry-flag-${index}`}
              style={{
                color: flag.tone === "error" ? "var(--color-error)" : "var(--color-warning)",
              }}
            >
              <AlertTriangle size={12} aria-hidden="true" /> {flag.text}
            </p>
          );
        }}
      />
      {attempts.size >= LONG_MODEL_LIST_AT && (
        <p
          className="text-xs"
          data-testid={`${id}-long-list-hint`}
          style={{ color: "var(--color-text-muted)" }}
        >
          {attempts.size} models — a full outage could take a while: each is tried, with its own
          retries, before the call fails.
        </p>
      )}
    </div>
  );
}
