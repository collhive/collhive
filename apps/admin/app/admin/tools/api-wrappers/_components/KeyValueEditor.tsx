"use client";

import { newId } from "@collhive/chat-ui";
import { Plus, X } from "lucide-react";
import { useState } from "react";

type Entry = { id: string; key: string; value: string };

const inputCls =
  "w-full rounded-none border bg-transparent px-2 py-1 text-xs text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]";
const inputStyle = { borderColor: "var(--color-border-dark)" };

export function KeyValueEditor({
  value,
  onChange,
  keyPlaceholder = "KEY",
  valuePlaceholder = "value",
}: {
  value: Record<string, string>;
  onChange: (updated: Record<string, string>) => void;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
}) {
  const [entries, setEntries] = useState<Entry[]>(() =>
    Object.entries(value).map(([k, v]) => ({ id: newId(), key: k, value: v }))
  );

  function commit(next: Entry[]) {
    setEntries(next);
    const rec: Record<string, string> = {};
    for (const { key, value: val } of next) {
      if (key.trim()) rec[key.trim()] = val;
    }
    onChange(rec);
  }

  function add() {
    commit([...entries, { id: newId(), key: "", value: "" }]);
  }

  function update(id: string, field: "key" | "value", val: string) {
    commit(entries.map((e) => (e.id === id ? { ...e, [field]: val } : e)));
  }

  function remove(id: string) {
    commit(entries.filter((e) => e.id !== id));
  }

  return (
    <div className="flex flex-col gap-1">
      {entries.map((e) => (
        <div key={e.id} className="flex items-center gap-1.5">
          <input
            value={e.key}
            onChange={(ev) => update(e.id, "key", ev.target.value)}
            placeholder={keyPlaceholder}
            className={`${inputCls} w-36 shrink-0 font-mono`}
            style={inputStyle}
          />
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            =
          </span>
          <input
            value={e.value}
            onChange={(ev) => update(e.id, "value", ev.target.value)}
            placeholder={valuePlaceholder}
            className={`${inputCls} flex-1`}
            style={inputStyle}
          />
          <button
            type="button"
            onClick={() => remove(e.id)}
            className="shrink-0 rounded-none p-0.5 transition-colors"
            style={{ color: "var(--color-error)" }}
            aria-label="Remove entry"
          >
            <X size={12} />
          </button>
        </div>
      ))}
      <button
        type="button"
        onClick={add}
        className="mt-0.5 self-start text-xs underline"
        style={{ color: "var(--color-accent-text)" }}
      >
        <Plus size={10} className="mr-0.5 inline" />
        Add env var
      </button>
    </div>
  );
}
