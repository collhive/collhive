"use client";

import type { SandboxRunnerConflict } from "@collhive/types";
import Link from "next/link";

/**
 * What a refused runner change says: the server's sentence, then the records
 * that keep the runner in use as links, up to the ten it names and "and N more". Used for a
 * refused delete and a refused disable.
 */
export function SandboxRunnerConflictNotice({ conflict }: { conflict: SandboxRunnerConflict }) {
  const records = conflict.records ?? [];
  const more = conflict.more ?? 0;
  return (
    <div
      role="alert"
      data-testid="sandbox-runner-conflict"
      className="flex flex-col gap-1 text-[13px]"
      style={{ color: "var(--color-error)" }}
    >
      <span>{conflict.message}</span>
      {records.length > 0 && (
        <span style={{ color: "var(--color-text-secondary)" }}>
          {records.map((r, i) => (
            <span key={`${r.kind}-${r.id}`}>
              {i > 0 ? ", " : ""}
              <Link
                href={
                  r.kind === "service"
                    ? `/admin/tools/services/${r.id}`
                    : `/admin/tools/environments/${r.id}`
                }
                className="underline"
              >
                {r.display_name}
              </Link>
            </span>
          ))}
          {more > 0 ? ` and ${more} more` : ""}
        </span>
      )}
    </div>
  );
}
