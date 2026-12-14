"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import { useId, useState } from "react";

/**
 * An "Input schema" disclosure (shared): the
 * JSON schema a tool publishes, read-only and pretty-printed in the
 * admin's code-block style. Collapsed by default; the toggle is a real
 * button with `aria-expanded`, and `aria-controls` names the region only
 * while it is mounted. `note` replaces the schema when there is none to
 * show (still loading, failed to load, tool absent from the manifest).
 */
export function ToolInputSchema({
  idKey,
  schema,
  note,
}: {
  /** Makes the button's `data-agent-id` unique on the page. */
  idKey: string;
  schema?: Record<string, unknown> | null;
  /** Shown instead of the schema (or "No input schema") when set. */
  note?: string;
}) {
  const [open, setOpen] = useState(false);
  const regionId = useId();

  return (
    <div>
      <button
        type="button"
        aria-expanded={open}
        // Only while open: the region is unmounted when closed, and
        // aria-controls must name an element that exists.
        aria-controls={open ? regionId : undefined}
        data-agent-id={`btn-tool-schema-${idKey}`}
        onClick={() => setOpen((o) => !o)}
        className="inline-flex items-center gap-1 rounded-none text-xs transition-opacity hover:opacity-80"
        style={{ color: "var(--color-text-muted)" }}
      >
        {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
        Input schema
      </button>
      {open && (
        <div id={regionId} className="mt-1.5">
          {!note && schema ? (
            <pre
              className="max-h-64 overflow-auto rounded-none p-2 font-mono text-xs"
              style={{
                background: "var(--color-surface-elevated)",
                color: "var(--color-text-secondary)",
              }}
            >
              {JSON.stringify(schema, null, 2)}
            </pre>
          ) : (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              {note ?? "No input schema"}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
