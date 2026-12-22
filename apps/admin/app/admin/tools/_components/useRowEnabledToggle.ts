"use client";

import { useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";

/** A tools-list row the toggle can act on. */
interface ToggleRow {
  id: string;
  display_name: string;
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
  apply,
  onChanged,
}: {
  apply: (row: T, enabled: boolean) => Promise<T>;
  onChanged: (updated: T) => void;
}) {
  const [disabling, setDisabling] = useState<T | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [refusals, setRefusals] = useState<Record<string, ToggleRefusal>>({});

  function clearRefusal(id: string) {
    setRefusals((prev) => {
      const { [id]: _gone, ...rest } = prev;
      return rest;
    });
  }

  async function run(row: T, enabled: boolean) {
    clearRefusal(row.id);
    setBusyId(row.id);
    try {
      onChanged(await apply(row, enabled));
    } catch (e) {
      const fallback = `Failed to ${enabled ? "enable" : "disable"} ${row.display_name}`;
      setRefusals((prev) => ({ ...prev, [row.id]: toggleRefusalOf(e, fallback) }));
    } finally {
      setBusyId(null);
    }
  }

  return {
    disabling,
    busyId,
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
