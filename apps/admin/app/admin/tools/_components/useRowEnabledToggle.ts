"use client";

import { useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";

/** A tools-list row the toggle can act on. */
interface ToggleRow {
  id: string;
  display_name: string;
  enabled: boolean;
}

/** What the server said when it refused to turn a row on (or off). */
export interface ToggleRefusal {
  message: string;
  /** The structured refusal's `code`, when the 422 carried one. */
  code: string | null;
  field: string | null;
}

/**
 * The refusal in *e*: the 422 `{code, field, message}` detail the three tool
 * kinds answer with, else the server's `detail` sentence, else *fallback*.
 */
export function toggleRefusalOf(e: unknown, fallback: string): ToggleRefusal {
  if (e && typeof e === "object") {
    const { status, detail } = e as { status?: unknown; detail?: unknown };
    if (status === 422 && Array.isArray(detail)) {
      // FastAPI's own list-shaped 422: the first item's message.
      const first = detail[0] as { msg?: unknown } | undefined;
      if (typeof first?.msg === "string" && first.msg) {
        return { message: first.msg, code: null, field: null };
      }
    }
    if (status === 422 && detail && typeof detail === "object" && !Array.isArray(detail)) {
      const { code, field, message } = detail as {
        code?: unknown;
        field?: unknown;
        message?: unknown;
      };
      if (typeof message === "string" && message) {
        return {
          message,
          code: typeof code === "string" ? code : null,
          field: typeof field === "string" ? field : null,
        };
      }
    }
  }
  return { message: apiErrorText(e, fallback), code: null, field: null };
}

/**
 * Enable / Disable from a tools list's row menu: the one state machine the
 * Services, Environments and MCP servers lists share. Enable acts at once and
 * a refusal is kept per row (`refusals`) for the page to show under that row;
 * Disable first parks the row in `disabling` for a confirm dialog, and only
 * `confirmDisable` calls the save. *apply* is the same save the record's edit
 * page uses, and returns the updated record, which goes to *onChanged*.
 */
export function useRowEnabledToggle<T extends ToggleRow>({
  rows,
  apply,
  onChanged,
}: {
  /** The rows as listed now: a refusal is dropped once its row's state changed. */
  rows: T[];
  apply: (row: T, enabled: boolean) => Promise<T>;
  onChanged: (updated: T) => void;
}) {
  const [disabling, setDisabling] = useState<T | null>(null);
  const [busyIds, setBusyIds] = useState<ReadonlySet<string>>(new Set());
  // Each refusal remembers the state its row was in, so a change of that state clears it.
  const [raw, setRaw] = useState<Record<string, ToggleRefusal & { wasEnabled: boolean }>>({});
  const refusals: Record<string, ToggleRefusal> = {};
  for (const [id, r] of Object.entries(raw)) {
    const row = rows.find((x) => x.id === id);
    if (row && row.enabled === r.wasEnabled) refusals[id] = r;
  }

  function clearRefusal(id: string) {
    setRaw((prev) => {
      const { [id]: _gone, ...rest } = prev;
      return rest;
    });
  }

  async function run(row: T, enabled: boolean) {
    clearRefusal(row.id);
    setBusyIds((prev) => new Set(prev).add(row.id));
    try {
      onChanged(await apply(row, enabled));
    } catch (e) {
      const fallback = `Failed to ${enabled ? "enable" : "disable"} ${row.display_name}`;
      setRaw((prev) => ({
        ...prev,
        [row.id]: { ...toggleRefusalOf(e, fallback), wasEnabled: row.enabled },
      }));
    } finally {
      setBusyIds((prev) => {
        const next = new Set(prev);
        next.delete(row.id);
        return next;
      });
    }
  }

  return {
    disabling,
    isBusy: (id: string) => busyIds.has(id),
    refusals,
    dismissRefusal: clearRefusal,
    enable: (row: T) => run(row, true),
    askDisable: (row: T) => setDisabling(row),
    cancelDisable: () => setDisabling(null),
    confirmDisable: async () => {
      const row = disabling;
      setDisabling(null);
      if (row) await run(row, false);
    },
  };
}
