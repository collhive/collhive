"use client";

import type { ServiceSourceWarning } from "@collhive/types";
import { TriangleAlert } from "lucide-react";
import { GoToLineButton } from "./GoToLineButton";

/**
 * Lines of the saved code that look like a credential is written in them (a
 * stored secret's value, or an obvious password / key / token literal). A
 * non-blocking warning, shown after a save and whenever the code is read. The messages name the secret,
 * never its value. Static text, so not an alert.
 */
export function ServiceSourceWarnings({
  warnings,
  onGoToLine,
}: {
  warnings: readonly ServiceSourceWarning[];
  onGoToLine: (line: number) => void;
}) {
  if (warnings.length === 0) return null;
  return (
    <section
      data-testid="service-source-warnings"
      aria-label="Credentials in the code"
      className="flex flex-col gap-2 border px-4 py-3 text-xs"
      style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
    >
      <span className="inline-flex items-center gap-1.5" style={{ color: "var(--color-warning)" }}>
        <TriangleAlert size={13} /> The code may contain a credential. Move it to the Secrets tab;
        saving is not blocked.
      </span>
      <ul className="flex flex-col gap-1">
        {warnings.map((w) => (
          <li key={`${w.line}-${w.kind}`} className="flex flex-wrap items-center gap-2">
            <span>{w.message}</span>
            <GoToLineButton line={w.line} onGo={onGoToLine} />
          </li>
        ))}
      </ul>
    </section>
  );
}
