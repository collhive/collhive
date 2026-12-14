"use client";

import type { ServiceRevisionResponse } from "@collhive/types";
import { diffLineKind } from "@/lib/services";

const LINE_STYLE = {
  add: {
    color: "var(--color-success)",
    background: "color-mix(in srgb, var(--color-success) 10%, transparent)",
  },
  del: {
    color: "var(--color-error)",
    background: "color-mix(in srgb, var(--color-error) 10%, transparent)",
  },
  hunk: { color: "var(--color-accent-text)", background: "transparent" },
  meta: { color: "var(--color-text-muted)", background: "transparent" },
  context: { color: "var(--color-text-secondary)", background: "transparent" },
} as const;

/**
 * What a version changed against the newest earlier version with different
 * code: the unified diff in a monospace block, added lines and removed lines
 * coloured. The server bounds the diff; `diff_truncated` says it was cut.
 */
export function ServiceVersionDiff({ revision }: { revision: ServiceRevisionResponse }) {
  if (!revision.diff_from_previous) {
    return (
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        No earlier version with different code.
      </p>
    );
  }
  const lines = revision.diff_from_previous.replace(/\n$/, "").split("\n");
  return (
    <div className="flex flex-col gap-2">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Changes in version {revision.number}
        {revision.previous_number != null && <> since version {revision.previous_number}</>}.
      </p>
      <section
        aria-label={`Changes in version ${revision.number}`}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard to be scrolled.
        tabIndex={0}
        className="max-h-96 overflow-auto"
        style={{ border: "1px solid var(--color-border-dark)" }}
      >
        <pre data-testid="service-diff" className="font-mono text-[11px] leading-relaxed">
          {lines.map((line, i) => {
            const kind = diffLineKind(line);
            return (
              <div
                // biome-ignore lint/suspicious/noArrayIndexKey: a diff line has no identity beyond its place
                key={i}
                data-kind={kind}
                className="whitespace-pre px-3"
                style={LINE_STYLE[kind]}
              >
                {line || " "}
              </div>
            );
          })}
        </pre>
      </section>
      {revision.diff_truncated && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          The diff is cut short: only the first part of the change is shown.
        </p>
      )}
    </div>
  );
}
