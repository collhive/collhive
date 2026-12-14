"use client";

import type { DefinitionChange } from "@collhive/types";
import { Btn } from "@/app/admin/_components/Btn";

/**
 * Field-by-field differences between a record and a newer version of its definition: the label, what it is now and what the version has. With `onApply`, each row has its own
 * explicit Apply button (a service's live settings are never applied with the draft).
 */
export function DefinitionChangeList({
  title,
  changes,
  onApply,
  applying,
}: {
  title: string;
  changes: DefinitionChange[];
  onApply?: (field: string) => void;
  applying?: string | null;
}) {
  if (changes.length === 0) return null;
  return (
    <div className="flex flex-col gap-1" data-testid={`changes-${title}`}>
      <span className="text-[11px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
        {title}
      </span>
      <ul className="flex flex-col gap-2">
        {changes.map((change) => (
          <li key={change.field} className="flex flex-wrap items-start gap-3 text-xs">
            <span
              className="w-48 shrink-0 font-semibold"
              style={{ color: "var(--color-text-primary)" }}
            >
              {change.label}
            </span>
            <span className="flex min-w-0 flex-1 flex-col gap-0.5 font-mono">
              <span
                className="whitespace-pre-wrap break-words"
                style={{ color: "var(--color-text-muted)" }}
              >
                Now: {change.before}
              </span>
              <span
                className="whitespace-pre-wrap break-words"
                style={{ color: "var(--color-text-primary)" }}
              >
                Version: {change.after}
              </span>
            </span>
            {onApply && (
              <Btn
                variant="ghost"
                size="sm"
                disabled={applying != null}
                data-agent-id={`btn-apply-setting-${change.field}`}
                onClick={() => onApply(change.field)}
              >
                {applying === change.field ? "Applying..." : `Apply ${change.label.toLowerCase()}`}
              </Btn>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
